from pathlib import Path

import pytest

from open_context.core.parsers import ParserRegistry, UnsupportedMediaTypeError, media_type_for
from open_context.core.parsers.text import HTMLTextParser, MarkdownParser, PlainTextParser


def test_markdown_heading_paths_and_title() -> None:
    md = b"# Title\nintro\n## A\none\n### A1\ntwo\n## B\nthree\n```\n# not a heading\n```\n"
    doc = MarkdownParser().parse(md, "text/markdown", "hint")
    assert doc.title == "Title"
    paths = [(s.location.heading_path, s.text.splitlines()[0]) for s in doc.sections]
    assert paths == [
        (("Title",), "intro"),
        (("Title", "A"), "one"),
        (("Title", "A", "A1"), "two"),
        (("Title", "B"), "three"),
    ]
    assert "# not a heading" in doc.sections[-1].text


def test_plain_text_title_from_first_line() -> None:
    doc = PlainTextParser().parse(b"My Title\n\npara one\n\n\npara two", "text/plain", "hint")
    assert doc.title == "My Title"
    assert doc.sections[0].text.endswith("para one\n\npara two")


def test_html_drops_scripts() -> None:
    html = (
        b"<html><head><title>T</title><script>evil()</script></head>"
        b"<body><p>a</p><p>b</p></body></html>"
    )
    doc = HTMLTextParser().parse(html, "text/html", "hint")
    assert doc.title == "T"
    assert "evil" not in doc.sections[0].text
    assert doc.sections[0].text == "a\n\nb"


def test_registry_and_media_types() -> None:
    reg = ParserRegistry.default()
    assert isinstance(reg.for_media_type("text/markdown"), MarkdownParser)
    assert media_type_for(Path("x.PDF")) == "application/pdf"
    assert (
        media_type_for(Path("x.XLSX"))
        == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    assert media_type_for(Path("x.exe")) is None
    with pytest.raises(UnsupportedMediaTypeError):
        reg.for_media_type("application/zip")
