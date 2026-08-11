from __future__ import annotations

import io

import pytest

from doc_dl.errors import DocDlError
from doc_dl.events import EventSink
from doc_dl.interactive import (
    DIRECT_FILE,
    DOCUMENT_HOST,
    ROUTE_ARCHIVE,
    ROUTE_DOWNLOAD,
    WEB_PAGE,
    analyze_url,
    choose_route,
    prompt_count,
    routes_for,
)


def quiet_sink() -> EventSink:
    return EventSink(quiet=True, stream=io.StringIO(), error_stream=io.StringIO(), color=False)


@pytest.mark.parametrize(
    ("url", "expected_kind", "expected_provider"),
    [
        ("https://example.com/report.pdf", DIRECT_FILE, "generic"),
        ("https://example.com/notes.docx", DIRECT_FILE, "generic"),
        ("https://www.slideshare.net/slideshow/a-deck/123", DOCUMENT_HOST, "slideshare"),
        ("https://www.dropbox.com/s/abc/file?dl=0", DOCUMENT_HOST, "dropbox"),
        ("https://news.example.com/world/a-story", WEB_PAGE, "generic"),
    ],
)
def test_analyze_url_classifies_links(url: str, expected_kind: str, expected_provider: str) -> None:
    analysis = analyze_url(url)
    assert analysis.kind == expected_kind
    assert analysis.provider == expected_provider


def test_document_links_recommend_downloading() -> None:
    routes = routes_for(analyze_url("https://www.slideshare.net/slideshow/a-deck/123"))
    assert routes[0].key == ROUTE_DOWNLOAD
    assert routes[0].recommended is True
    # Archiving stays reachable, since the guess is only a hint.
    assert any(route.key == ROUTE_ARCHIVE for route in routes)


def test_plain_pages_recommend_archiving() -> None:
    routes = routes_for(analyze_url("https://news.example.com/world/a-story"))
    assert routes[0].key == ROUTE_ARCHIVE
    assert routes[0].recommended is True
    assert any(route.key == ROUTE_DOWNLOAD for route in routes)


def test_exactly_one_route_is_ever_recommended() -> None:
    for url in (
        "https://example.com/report.pdf",
        "https://www.scribd.com/document/1/a",
        "https://news.example.com/world/a-story",
    ):
        routes = routes_for(analyze_url(url))
        assert sum(route.recommended for route in routes) == 1


def test_choose_route_returns_the_numbered_pick() -> None:
    routes = routes_for(analyze_url("https://news.example.com/world/a-story"))
    picked = choose_route(quiet_sink(), routes, stream=io.StringIO(), reader=io.StringIO("2\n"))
    assert picked.key == routes[1].key


def test_choose_route_reprompts_until_a_valid_number() -> None:
    routes = routes_for(analyze_url("https://news.example.com/world/a-story"))
    out = io.StringIO()
    picked = choose_route(quiet_sink(), routes, stream=out, reader=io.StringIO("banana\n99\n1\n"))
    assert picked.key == routes[0].key
    assert "Enter a number" in out.getvalue()


def test_choose_route_cancels_on_zero() -> None:
    routes = routes_for(analyze_url("https://news.example.com/world/a-story"))
    with pytest.raises(KeyboardInterrupt):
        choose_route(quiet_sink(), routes, stream=io.StringIO(), reader=io.StringIO("0\n"))


def test_prompt_count_uses_the_default_on_an_empty_answer() -> None:
    value = prompt_count(
        quiet_sink(), "How many pages", 3, stream=io.StringIO(), reader=io.StringIO("\n")
    )
    assert value == 3


def test_prompt_count_rejects_a_non_number() -> None:
    with pytest.raises(DocDlError) as raised:
        prompt_count(
            quiet_sink(), "How many pages", 3, stream=io.StringIO(), reader=io.StringIO("lots\n")
        )
    assert raised.value.identifier == "invalid_arguments"


def test_choose_is_rejected_alongside_machine_readable_modes() -> None:
    from doc_dl.cli import run

    assert run(["https://example.com/a.pdf", "--choose", "--json"]) == 2
    assert run(["https://example.com/a.pdf", "--choose", "--quiet"]) == 2


def test_choose_is_rejected_alongside_batch(tmp_path) -> None:
    from doc_dl.cli import run

    batch_file = tmp_path / "urls.txt"
    batch_file.write_text("https://example.com/a.pdf\n", encoding="utf-8")
    assert run(["--batch", str(batch_file), "--choose"]) == 2
