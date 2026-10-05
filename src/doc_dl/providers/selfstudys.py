from __future__ import annotations

import re
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin

from doc_dl.errors import DocDlError
from doc_dl.models import CandidateKind, DocumentCandidate
from doc_dl.providers.base import Provider

_SELFSTUDYS_BOOK = re.compile(
    r"^https?://(?:www\.)?selfstudys\.com/books/[^?#]+/\d+/?(?:[?#].*)?$",
    flags=re.IGNORECASE,
)

# The viewer bundles its own copy of pdf.js; the global it lands in varies by build.
_FIND_PDFJS = (
    "const lib = [window['pdfjs-dist/build/pdf'], window.pdfjsLib, window.PDFJS]"
    ".find((item) => item && typeof item.getDocument === 'function');"
)
_OPEN_DOCUMENT = (
    "if (!lib) throw new Error('pdf.js is not available');"
    "if (!window.__docDlPdf) {"
    "  const source = new URL("
    "    document.getElementById('PDFF').getAttribute('source'), location.href).href;"
    "  const task = lib.getDocument({ url: source });"
    "  window.__docDlPdf = task.promise || task;"
    "}"
    "const doc = await window.__docDlPdf;"
)
# Native page size is 1700pt wide; cap it so a page capture stays a sane size.
_MAX_RENDER_WIDTH = 1700


class _ViewerParser(HTMLParser):
    """Finds the flipbook viewer's PDF URL and the page's title.

    The page shows the PDF through a PDFFlip viewer, which fetches it from the
    ``source`` attribute of ``<div id="PDFF">``. That URL has no file
    extension, so generic link discovery never recognises it.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.source: str | None = None
        self.og_title: str | None = None
        self._in_title = False
        self._title_chunks: list[str] = []

    @property
    def title(self) -> str | None:
        raw = self.og_title or "".join(self._title_chunks)
        return raw.strip() or None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {name.casefold(): value for name, value in attrs}
        lowered = tag.casefold()
        if lowered == "div" and values.get("id") == "PDFF" and values.get("source"):
            self.source = self.source or values["source"]
        elif lowered == "meta" and values.get("property") == "og:title" and values.get("content"):
            self.og_title = self.og_title or values["content"]
        elif lowered == "title":
            self._in_title = True

    def handle_endtag(self, tag: str) -> None:
        if tag.casefold() == "title":
            self._in_title = False

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self._title_chunks.append(data)


class SelfStudysProvider(Provider):
    name = "selfstudys"
    supports_authentication = False
    # Normally the PDF is fetched as-is. If that is refused, pages are
    # rendered with the viewer's own pdf.js: the viewer itself draws into a
    # WebGL page-turn canvas, which is no good to screenshot.
    supports_render = True

    def match(self, url: str) -> int:
        return 100 if _SELFSTUDYS_BOOK.match(url) else 0

    def activate(self, page: Any, timeout_ms: float) -> None:
        try:
            page.wait_for_function("() => {" + _FIND_PDFJS + " return !!lib; }", timeout=timeout_ms)
        except Exception as exc:
            raise DocDlError(
                "extraction_failed",
                "The SelfStudys viewer did not load its PDF library",
                detail=str(exc),
            ) from exc

    def render_page_numbers(self, page: Any) -> list[int]:
        count = page.evaluate(
            "async () => {" + _FIND_PDFJS + _OPEN_DOCUMENT + " return doc.numPages; }"
        )
        return list(range(1, int(count) + 1))

    def load_render_page(self, page: Any, page_number: int, timeout_ms: float) -> str | None:
        selector = page.evaluate(
            """
            async ({ pageNumber, timeoutMs, maxWidth }) => {
            """
            + _FIND_PDFJS
            + _OPEN_DOCUMENT
            + """
              const work = (async () => {
                const pdfPage = await doc.getPage(pageNumber);
                const native = pdfPage.getViewport(1);
                const viewport = pdfPage.getViewport(Math.min(1, maxWidth / native.width));
                const canvas = document.createElement('canvas');
                canvas.id = `doc_dl_pdf_page_${pageNumber}`;
                canvas.width = Math.ceil(viewport.width);
                canvas.height = Math.ceil(viewport.height);
                // Fixed and topmost so the site's own header, ads and page-turn
                // viewer can't cover it or shift it while it is captured.
                canvas.style.cssText =
                  'position:fixed;top:0;left:0;z-index:2147483647;background:#fff;display:block;';
                document.body.appendChild(canvas);
                const task = pdfPage.render({
                  canvasContext: canvas.getContext('2d'),
                  viewport,
                });
                await (task.promise || task);
                return `#${canvas.id}`;
              })();
              const timeout = new Promise((_, reject) =>
                setTimeout(() => reject(new Error('page render timed out')), timeoutMs)
              );
              return await Promise.race([work, timeout]);
            }
            """,
            {"pageNumber": page_number, "timeoutMs": timeout_ms, "maxWidth": _MAX_RENDER_WIDTH},
        )
        return str(selector) if selector else None

    def release_render_page(self, page: Any, page_number: int) -> None:
        page.evaluate(
            """
            (pageNumber) => {
              const canvas = document.getElementById(`doc_dl_pdf_page_${pageNumber}`);
              if (canvas) canvas.remove();
            }
            """,
            page_number,
        )

    def document_candidates_from_html(self, html: str, url: str) -> list[DocumentCandidate]:
        parser = _ViewerParser()
        parser.feed(html)
        if not parser.source:
            return []
        title = parser.title
        return [
            DocumentCandidate(
                url=urljoin(url, parser.source.strip()),
                strategy="static-html",
                provider=self.name,
                kind=CandidateKind.ORIGINAL,
                media_type="application/pdf",
                filename=f"{title}.pdf" if title else None,
                confidence=100,
                headers={"Referer": url},
                metadata={"source": "pdfflip-viewer"},
            )
        ]
