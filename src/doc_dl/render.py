from __future__ import annotations

import io
import math
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PIL import Image, ImageStat, UnidentifiedImageError
from pypdf import PdfReader, PdfWriter

from doc_dl.errors import DocDlError
from doc_dl.events import EventSink
from doc_dl.models import Provenance
from doc_dl.providers.base import Provider
from doc_dl.verify import verify_document

_CAPTURE_VIEWPORT_MARGIN = 128
_MAX_CAPTURE_VIEWPORT_HEIGHT = 16_384
_MEASURE_RETRY_BUDGET_MS = 2_000


@dataclass(frozen=True, slots=True)
class RenderedArtifact:
    path: Path
    provenance: Provenance
    page_count: int


def temporary_pdf_path() -> Path:
    with tempfile.NamedTemporaryFile(
        prefix="doc-dl-render-", suffix=".pdf", delete=False
    ) as handle:
        path = Path(handle.name)
    path.unlink(missing_ok=True)
    return path


def write_image_page_pdf(image_bytes: bytes, output: Path, *, allow_blank: bool = False) -> None:
    """Encode one page image (screenshot or directly-fetched) as a
    single-page PDF, rejecting anything too small or visually blank."""
    try:
        with Image.open(io.BytesIO(image_bytes)) as source:
            source.load()
            if source.width < 10 or source.height < 10:
                raise DocDlError(
                    "render_incomplete",
                    "A viewer page has invalid dimensions",
                )

            thumbnail = source.convert("RGB")
            thumbnail.thumbnail((256, 256), Image.Resampling.LANCZOS)
            gray = thumbnail.convert("L")
            histogram = gray.histogram()
            pixel_count = max(1, thumbnail.width * thumbnail.height)
            nonwhite_ratio = sum(histogram[:245]) / pixel_count
            brightness_stddev = float(ImageStat.Stat(gray).stddev[0])
            brightness_mean = float(ImageStat.Stat(gray).mean[0])
            if (
                not allow_blank
                and nonwhite_ratio < 0.001
                and brightness_stddev < 0.5
                and brightness_mean > 245
            ):
                raise DocDlError(
                    "render_incomplete",
                    "A captured viewer page is visually blank",
                )

            if "A" in source.getbands():
                image = Image.new("RGB", source.size, "white")
                image.paste(source.convert("RGB"), mask=source.getchannel("A"))
            else:
                image = source.convert("RGB")
            image.save(
                output,
                format="PDF",
                resolution=96.0,
                quality=92,
                optimize=True,
            )
    except DocDlError:
        raise
    except (OSError, UnidentifiedImageError, ValueError) as exc:
        raise DocDlError(
            "render_incomplete",
            "A captured viewer page could not be encoded as PDF",
            detail=str(exc),
        ) from exc


def append_single_page(writer: PdfWriter, path: Path, page_number: int) -> None:
    try:
        reader = PdfReader(io.BytesIO(path.read_bytes()), strict=False)
    except Exception as exc:
        raise DocDlError(
            "corrupt_document",
            f"Rendered page {page_number} is not a valid PDF",
            detail=str(exc),
        ) from exc
    if len(reader.pages) != 1:
        raise DocDlError(
            "render_incomplete",
            f"Rendered document page {page_number} produced {len(reader.pages)} PDF sheets",
        )
    if len(reader.pages[0].images) < 1:
        raise DocDlError(
            "render_incomplete",
            f"Rendered document page {page_number} contains no visible image content",
        )
    writer.add_page(reader.pages[0])


def write_merged_pdf(writer: PdfWriter, output: Path) -> None:
    try:
        with output.open("wb") as handle:
            writer.write(handle)
    except OSError as exc:
        raise DocDlError(
            "filesystem_failure",
            "The reconstructed PDF could not be written",
            detail=str(exc),
        ) from exc


class PdfRenderer:
    def __init__(self, sink: EventSink) -> None:
        self.sink = sink

    def render(
        self,
        page: Any,
        provider: Provider,
        *,
        timeout_ms: float,
    ) -> RenderedArtifact:
        output = temporary_pdf_path()
        try:
            if provider.name != "generic":
                page_numbers = provider.render_page_numbers(page)
                if page_numbers:
                    count = self._render_provider_pages(
                        page,
                        provider,
                        page_numbers,
                        output,
                        timeout_ms,
                    )
                    return RenderedArtifact(output, Provenance.RECONSTRUCTED, count)

            selector = self._generic_page_selector(page)
            if selector:
                count = self._render_generic_pages(page, selector, output, timeout_ms)
                return RenderedArtifact(output, Provenance.RECONSTRUCTED, count)
        except Exception:
            output.unlink(missing_ok=True)
            raise

        output.unlink(missing_ok=True)
        raise DocDlError(
            "candidate_not_found",
            "The browser page did not expose document page containers for reconstruction",
        )

    def _render_provider_pages(
        self,
        page: Any,
        provider: Provider,
        page_numbers: list[int],
        output: Path,
        timeout_ms: float,
    ) -> int:
        writer = PdfWriter()
        with tempfile.TemporaryDirectory(prefix="doc-dl-page-spool-") as spool:
            spool_path = Path(spool)
            for index, page_number in enumerate(page_numbers, start=1):
                self.sink.emit(
                    "download_progress",
                    message=f"Reconstructing page {index}/{len(page_numbers)}",
                    downloaded=index - 1,
                    total=len(page_numbers),
                    unit="pages",
                )
                # Viewer pages occasionally stall (lazy loader never fires, an
                # image request drops). Release and re-request the page a few
                # times before giving up on a document hundreds of pages long.
                selector = None
                for load_attempt in range(3):
                    try:
                        selector = provider.load_render_page(page, page_number, timeout_ms)
                        break
                    except DocDlError as exc:
                        if load_attempt == 2 or exc.identifier != "render_incomplete":
                            raise
                        provider.release_render_page(page, page_number)
                        page.wait_for_timeout(1500)
                if not selector:
                    raise DocDlError(
                        "render_incomplete",
                        f"Provider did not expose a selector for page {page_number}",
                    )
                self.sink.emit(
                    "download_progress",
                    message=f"Capturing page {index}/{len(page_numbers)}",
                    downloaded=index - 1,
                    total=len(page_numbers),
                    unit="pages",
                )
                page_file = spool_path / f"page-{index:06d}.pdf"
                try:
                    # A blank capture is either a page that had not painted yet
                    # or a genuinely blank page (book separators). Re-capture a
                    # couple of times, then keep it as-is rather than aborting
                    # a whole document over one empty page.
                    for attempt in range(3):
                        last = attempt == 2
                        try:
                            self._capture_element_pdf(
                                page,
                                page.locator(selector).first,
                                page_file,
                                timeout_ms,
                                allow_blank=last,
                            )
                            break
                        except DocDlError as exc:
                            if last or "visually blank" not in exc.message:
                                raise
                            page.wait_for_timeout(1500)
                    append_single_page(writer, page_file, page_number)
                    self.sink.emit(
                        "download_progress",
                        message=f"Completed page {index}/{len(page_numbers)}",
                        downloaded=index,
                        total=len(page_numbers),
                        unit="pages",
                    )
                finally:
                    provider.release_render_page(page, page_number)
            write_merged_pdf(writer, output)

        verify_document(output, media_type_hint="application/pdf", expected_pages=len(page_numbers))
        return len(page_numbers)

    def _render_generic_pages(
        self,
        page: Any,
        selector: str,
        output: Path,
        timeout_ms: float,
    ) -> int:
        locator = page.locator(selector)
        count = locator.count()
        if count < 1:
            raise DocDlError("candidate_not_found", "No generic viewer pages were found")

        writer = PdfWriter()
        with tempfile.TemporaryDirectory(prefix="doc-dl-page-spool-") as spool:
            spool_path = Path(spool)
            for index in range(count):
                self.sink.emit(
                    "download_progress",
                    message=f"Reconstructing page {index + 1}/{count}",
                    downloaded=index,
                    total=count,
                    unit="pages",
                )
                target = locator.nth(index)
                page_file = spool_path / f"page-{index + 1:06d}.pdf"
                self._capture_element_pdf(page, target, page_file, timeout_ms)
                append_single_page(writer, page_file, index + 1)
            write_merged_pdf(writer, output)

        verify_document(output, media_type_hint="application/pdf", expected_pages=count)
        return count

    def _capture_element_pdf(
        self,
        page: Any,
        target: Any,
        output: Path,
        timeout_ms: float,
        *,
        allow_blank: bool = False,
    ) -> None:
        target.wait_for(state="attached", timeout=timeout_ms)
        page.emulate_media(media="screen")
        original_viewport = self._viewport_size(page)
        try:
            # Scroll-virtualized viewers (Scribd's included) can leave an
            # "attached" page as an empty placeholder with no layout until it
            # is actually scrolled into view, so do that before measuring it.
            target.scroll_into_view_if_needed(timeout=timeout_ms)
            self._fit_viewport_to_target(page, target, original_viewport, timeout_ms)
            target.scroll_into_view_if_needed(timeout=timeout_ms)
            self._wait_for_images(target, timeout_ms)
            page.evaluate(
                """
                () => new Promise((resolve) => {
                  requestAnimationFrame(() => requestAnimationFrame(resolve));
                })
                """
            )
            png = target.screenshot(
                type="png",
                animations="disabled",
                caret="hide",
                scale="device",
                timeout=timeout_ms,
            )
        except DocDlError:
            raise
        except Exception as exc:
            raise DocDlError(
                "browser_failed",
                "Chromium could not capture a viewer page",
                detail=str(exc),
            ) from exc
        finally:
            if original_viewport is not None and self._viewport_size(page) != original_viewport:
                page.set_viewport_size(original_viewport)
        write_image_page_pdf(png, output, allow_blank=allow_blank)

    @staticmethod
    def _viewport_size(page: Any) -> dict[str, int] | None:
        viewport = page.viewport_size
        if not viewport:
            return None
        return {
            "width": int(viewport["width"]),
            "height": int(viewport["height"]),
        }

    @staticmethod
    def _measure_target(
        page: Any,
        target: Any,
        timeout_ms: float,
    ) -> dict[str, float]:
        """Read a bounding box, tolerating the brief window where a
        scroll-virtualized viewer has scrolled an element into view but not
        yet finished laying it out."""
        deadline = time.monotonic() + min(timeout_ms, _MEASURE_RETRY_BUDGET_MS) / 1000
        box = target.bounding_box()
        while box is None and time.monotonic() < deadline:
            page.wait_for_timeout(150)
            box = target.bounding_box()
        if box is None:
            raise DocDlError(
                "render_incomplete",
                "A viewer page has no measurable dimensions",
            )
        return box

    @classmethod
    def _fit_viewport_to_target(
        cls,
        page: Any,
        target: Any,
        original_viewport: dict[str, int] | None,
        timeout_ms: float,
    ) -> None:
        if original_viewport is None:
            return

        current_height = original_viewport["height"]
        for _ in range(3):
            box = cls._measure_target(page, target, timeout_ms)
            required_height = max(
                original_viewport["height"],
                math.ceil(float(box["height"])) + _CAPTURE_VIEWPORT_MARGIN,
            )
            if required_height <= current_height:
                return
            if required_height > _MAX_CAPTURE_VIEWPORT_HEIGHT:
                raise DocDlError(
                    "render_incomplete",
                    "A viewer page exceeds Chromium's safe capture height",
                    detail=(
                        f"Required viewport height {required_height}px exceeds "
                        f"the {_MAX_CAPTURE_VIEWPORT_HEIGHT}px limit."
                    ),
                )
            page.set_viewport_size(
                {
                    "width": original_viewport["width"],
                    "height": required_height,
                }
            )
            current_height = required_height

        box = cls._measure_target(page, target, timeout_ms)
        target_exceeds_viewport = (
            math.ceil(float(box["height"])) + _CAPTURE_VIEWPORT_MARGIN > current_height
        )
        if target_exceeds_viewport:
            raise DocDlError(
                "render_incomplete",
                "A viewer page did not stabilize within the capture viewport",
            )

    @staticmethod
    def _wait_for_images(locator: Any, timeout_ms: float) -> None:
        try:
            locator.evaluate(
                """
                async (element, timeoutMs) => {
                  const started = Date.now();
                  while (Date.now() - started < timeoutMs) {
                    const images = Array.from(element.querySelectorAll('img'));
                    if (images.every((image) => image.complete && image.naturalWidth > 0)) return;
                    await new Promise((resolve) => setTimeout(resolve, 100));
                  }
                  throw new Error('viewer images did not finish loading');
                }
                """,
                timeout_ms,
            )
        except Exception as exc:
            raise DocDlError(
                "render_incomplete",
                "A viewer page image did not finish loading",
                detail=str(exc),
            ) from exc

    @staticmethod
    def _generic_page_selector(page: Any) -> str | None:
        selectors = (
            "[data-doc-page]",
            "[data-page-number].page",
            ".pdf-page[data-page-number]",
            ".document-page[data-page]",
        )
        for selector in selectors:
            if page.locator(selector).count() > 0:
                return selector
        return None
