"""Guided route selection for a single link.

`--choose` exists because the right command genuinely depends on what the
link turns out to be, and that is not obvious from the outside: a SlideShare
deck wants `download` (its provider rebuilds the real slides), while a news
article wants `archive` (there is no file to find). Rather than make someone
learn that mapping, this inspects the link, says what it looks like, and
offers only the routes that make sense for it.

The read is deliberately based on the URL alone -- no network call -- so the
menu appears instantly and cannot fail on a slow or bot-walled site. That
makes it a strong hint rather than a certainty, which is why every route
stays reachable and the recommendation is only ever marked, never forced.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO
from urllib.parse import urlsplit

from doc_dl.errors import DocDlError
from doc_dl.events import EventSink, safe_print
from doc_dl.providers.registry import ProviderRegistry
from doc_dl.ui import BOLD, CYAN, DIM, GREEN
from doc_dl.urls import display_host, validate_url
from doc_dl.verify import DOCUMENT_EXTENSIONS

DIRECT_FILE = "direct-file"
DOCUMENT_HOST = "document-host"
WEB_PAGE = "web-page"

ROUTE_DOWNLOAD = "download"
ROUTE_DOWNLOAD_ORIGINAL = "download-original-only"
ROUTE_ARCHIVE = "archive"
ROUTE_ARCHIVE_LIMITED = "archive-limited"


@dataclass(frozen=True, slots=True)
class UrlAnalysis:
    url: str
    site: str
    provider: str
    kind: str
    extension: str | None

    @property
    def headline(self) -> str:
        if self.kind == DIRECT_FILE:
            return f"a direct {self.extension.lstrip('.').upper()} file link"
        if self.kind == DOCUMENT_HOST:
            return f"a document on {self.site}, which doc-dl has a dedicated provider for"
        return "a web page rather than a file"

    @property
    def rationale(self) -> str:
        if self.kind == DIRECT_FILE:
            return "The link points straight at a file, so downloading it gets you the real thing."
        if self.kind == DOCUMENT_HOST:
            return (
                f"The {self.provider} provider fetches the document itself instead of "
                "screenshotting a browser, so it is both higher quality and less likely "
                "to trip a bot check."
            )
        return (
            "Nothing about the link suggests a file behind it, so a page snapshot is "
            "usually what you want. Downloading is still worth a try if you expect a "
            "'Download' button on the page."
        )


@dataclass(frozen=True, slots=True)
class Route:
    key: str
    label: str
    command: str
    recommended: bool = False


def analyze_url(url: str, registry: ProviderRegistry | None = None) -> UrlAnalysis:
    url = validate_url(url)
    registry = registry or ProviderRegistry()
    try:
        provider = registry.select(url)
    except DocDlError:
        provider_name = "generic"
    else:
        provider_name = provider.name

    extension = Path(urlsplit(url).path).suffix.casefold() or None
    if extension in DOCUMENT_EXTENSIONS:
        kind = DIRECT_FILE
    elif provider_name != "generic":
        kind = DOCUMENT_HOST
    else:
        kind = WEB_PAGE

    return UrlAnalysis(
        url=url,
        site=display_host(url) or "this site",
        provider=provider_name,
        kind=kind,
        extension=extension,
    )


def routes_for(analysis: UrlAnalysis) -> list[Route]:
    """The routes worth offering, most-likely-wanted first.

    Every route stays available whatever the link looks like -- the guess
    only decides the order and which one is marked. A wrong guess should
    cost a glance, never a second command.
    """
    download = Route(
        ROUTE_DOWNLOAD,
        "Download the document",
        "doc-dl URL",
        recommended=analysis.kind != WEB_PAGE,
    )
    original_only = Route(
        ROUTE_DOWNLOAD_ORIGINAL,
        "Download, but only the publisher's own file (never a rebuild)",
        "doc-dl URL --original-only",
    )
    archive = Route(
        ROUTE_ARCHIVE,
        "Snapshot the page as a PDF",
        "doc-dl archive URL",
        recommended=analysis.kind == WEB_PAGE,
    )
    archive_limited = Route(
        ROUTE_ARCHIVE_LIMITED,
        "Snapshot only the first few pages",
        "doc-dl archive URL --max-pages N",
    )

    if analysis.kind == WEB_PAGE:
        return [archive, archive_limited, download]
    return [download, original_only, archive]


def require_interactive_terminal() -> None:
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise DocDlError(
            "invalid_arguments",
            "--choose needs an interactive terminal",
            detail="In a script, pass the flags directly instead (see 'doc-dl' with no arguments).",
        )


def render_analysis(
    sink: EventSink, analysis: UrlAnalysis, *, stream: TextIO | None = None
) -> None:
    out = stream or sys.stdout

    def line(text: str = "", *codes: str) -> None:
        safe_print(sink._colorize(text, *codes) if (codes and sink.color) else text, file=out)

    line()
    line(f"  {analysis.site}", DIM)
    line(f"  This looks like {analysis.headline}.", BOLD)
    line(f"  {analysis.rationale}", DIM)


def choose_route(
    sink: EventSink,
    routes: list[Route],
    *,
    stream: TextIO | None = None,
    reader: TextIO | None = None,
) -> Route:
    """Show the numbered menu and return the picked route.

    Cancelling raises KeyboardInterrupt so it lands on the same clean
    "Operation interrupted" path as Ctrl-C, rather than inventing a
    second way for the program to stop on purpose.
    """
    out = stream or sys.stdout
    source = reader or sys.stdin

    def line(text: str = "", *codes: str) -> None:
        safe_print(sink._colorize(text, *codes) if (codes and sink.color) else text, file=out)

    line()
    line("  What would you like to do?", BOLD)
    for index, route in enumerate(routes, start=1):
        marker = "  (recommended)" if route.recommended else ""
        line(f"  {index}. {route.label}{marker}", GREEN if route.recommended else "")
        line(f"     {route.command}", DIM)
    line("  0. Cancel", DIM)

    while True:
        safe_print("", file=out, end="")
        safe_print(
            sink._colorize("  Choice: ", CYAN) if sink.color else "  Choice: ",
            file=out,
            end="",
        )
        entered = (source.readline() or "").strip()
        if entered == "0":
            raise KeyboardInterrupt
        if entered.isdigit() and 1 <= int(entered) <= len(routes):
            return routes[int(entered) - 1]
        line(f"  Enter a number between 0 and {len(routes)}.", DIM)


def prompt_count(
    sink: EventSink,
    label: str,
    default: int,
    *,
    stream: TextIO | None = None,
    reader: TextIO | None = None,
) -> int:
    out = stream or sys.stdout
    source = reader or sys.stdin
    prompt = f"  {label} [{default}]: "
    safe_print(sink._colorize(prompt, CYAN) if sink.color else prompt, file=out, end="")
    entered = (source.readline() or "").strip()
    if not entered:
        return default
    if entered.isdigit() and int(entered) >= 1:
        return int(entered)
    raise DocDlError("invalid_arguments", f"{label} must be a whole number of 1 or more")
