"""Parser registry: picks a parser by media type."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import PurePath

from open_context.core.interfaces import Parser
from open_context.core.parsers.docling_parser import DOCX, PDF, XLSX, DoclingParser
from open_context.core.parsers.text import HTMLTextParser, MarkdownParser, PlainTextParser

_EXT_TO_MEDIA = {
    ".md": "text/markdown",
    ".markdown": "text/markdown",
    ".txt": "text/plain",
    ".html": "text/html",
    ".htm": "text/html",
    ".pdf": PDF,
    ".docx": DOCX,
    ".xlsx": XLSX,
}


SUPPORTED_EXTENSIONS = tuple(sorted(_EXT_TO_MEDIA))
"""File extensions a folder source ingests."""


def media_type_for(path: PurePath) -> str | None:
    """Media type for a file name, or None if unsupported."""
    return _EXT_TO_MEDIA.get(path.suffix.lower())


class UnsupportedMediaTypeError(ValueError):
    """No registered parser handles this media type."""


class ParserRegistry:
    """Ordered collection of parsers; the first that accepts a media type wins."""

    def __init__(self, parsers: Sequence[Parser]) -> None:
        self._parsers = list(parsers)

    @classmethod
    def default(cls) -> ParserRegistry:
        """Text parsers plus Docling for PDF/DOCX (Docling loads lazily)."""
        return cls([MarkdownParser(), PlainTextParser(), HTMLTextParser(), DoclingParser()])

    def for_media_type(self, media_type: str) -> Parser:
        """Return the parser for ``media_type``."""
        for p in self._parsers:
            if p.can_parse(media_type):
                return p
        raise UnsupportedMediaTypeError(media_type)


__all__ = [
    "SUPPORTED_EXTENSIONS",
    "ParserRegistry",
    "UnsupportedMediaTypeError",
    "media_type_for",
]
