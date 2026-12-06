"""Dependency-free parsers for Markdown, plain text and HTML."""

from __future__ import annotations

import re
from html.parser import HTMLParser

from open_context.core.models import Location, ParsedDocument, Section

_MD_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")


def _decode(data: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1")


def _paragraphs(text: str) -> list[str]:
    return [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]


class MarkdownParser:
    """Splits Markdown by ATX headings and keeps the heading path as location."""

    media_types = ("text/markdown",)

    def can_parse(self, media_type: str) -> bool:
        """See ``Parser.can_parse``."""
        return media_type in self.media_types

    def parse(self, data: bytes, media_type: str, title_hint: str) -> ParsedDocument:
        """See ``Parser.parse``."""
        text = _decode(data)
        title = title_hint
        stack: list[tuple[int, str]] = []
        sections: list[Section] = []
        buf: list[str] = []
        in_code = False

        def flush() -> None:
            body = "\n".join(buf).strip()
            buf.clear()
            if body:
                path = tuple(h for _, h in stack)
                sections.append(Section(text=body, location=Location(heading_path=path)))

        for line in text.splitlines():
            if line.lstrip().startswith("```"):
                in_code = not in_code
            m = None if in_code else _MD_HEADING.match(line)
            if m:
                flush()
                level, heading = len(m.group(1)), m.group(2).strip()
                if level == 1 and title == title_hint:
                    title = heading
                while stack and stack[-1][0] >= level:
                    stack.pop()
                stack.append((level, heading))
            else:
                buf.append(line)
        flush()
        return ParsedDocument(title=title, sections=sections)


class PlainTextParser:
    """Treats the first non-empty line as title; body split into paragraphs."""

    media_types = ("text/plain",)

    def can_parse(self, media_type: str) -> bool:
        """See ``Parser.can_parse``."""
        return media_type in self.media_types

    def parse(self, data: bytes, media_type: str, title_hint: str) -> ParsedDocument:
        """See ``Parser.parse``."""
        text = _decode(data).strip()
        first = text.splitlines()[0].strip() if text else ""
        title = first if 0 < len(first) <= 120 else title_hint
        body = "\n\n".join(_paragraphs(text))
        sections = [Section(text=body)] if body else []
        return ParsedDocument(title=title, sections=sections)


class _HTMLText(HTMLParser):
    _SKIP = frozenset({"script", "style", "noscript", "template"})
    _BLOCK = frozenset(
        {
            "p",
            "div",
            "br",
            "li",
            "tr",
            "h1",
            "h2",
            "h3",
            "h4",
            "h5",
            "h6",
            "section",
            "article",
            "table",
            "ul",
            "ol",
            "pre",
            "blockquote",
        }
    )

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.title = ""
        self._skip = 0
        self._in_title = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self._SKIP:
            self._skip += 1
        elif tag == "title":
            self._in_title = True
        elif tag in self._BLOCK:
            self.parts.append("\n\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._SKIP and self._skip:
            self._skip -= 1
        elif tag == "title":
            self._in_title = False
        elif tag in self._BLOCK:
            self.parts.append("\n\n")

    def handle_data(self, data: str) -> None:
        if self._skip:
            return
        if self._in_title:
            self.title += data
        else:
            self.parts.append(data)


class HTMLTextParser:
    """Extracts visible text from HTML (scripts/styles dropped)."""

    media_types = ("text/html",)

    def can_parse(self, media_type: str) -> bool:
        """See ``Parser.can_parse``."""
        return media_type in self.media_types

    def parse(self, data: bytes, media_type: str, title_hint: str) -> ParsedDocument:
        """See ``Parser.parse``."""
        p = _HTMLText()
        p.feed(_decode(data))
        text = re.sub(r"[ \t]+", " ", "".join(p.parts))
        body = "\n\n".join(_paragraphs(text))
        return ParsedDocument(
            title=p.title.strip() or title_hint,
            sections=[Section(text=body)] if body else [],
        )
