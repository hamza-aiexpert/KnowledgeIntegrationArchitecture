"""PDF/DOCX/XLSX parser backed by Docling (optional ``ml`` extra).

Docling is imported lazily so the core package works without it. Items are
grouped into sections by (page number, heading path) so citations can point at
a page and a heading.
"""

from __future__ import annotations

from io import BytesIO
from typing import Any

from open_context.core.models import Location, ParsedDocument, Section

PDF = "application/pdf"
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


class DoclingParser:
    """Parses PDF, DOCX and XLSX into located sections using Docling."""

    media_types = (PDF, DOCX, XLSX)

    def __init__(self, ocr: bool = False) -> None:
        self._converter: Any = None
        self._ocr = ocr

    def can_parse(self, media_type: str) -> bool:
        """See ``Parser.can_parse``."""
        return media_type in self.media_types

    def _get_converter(self) -> Any:
        if self._converter is None:
            try:
                from docling.datamodel.base_models import InputFormat
                from docling.datamodel.pipeline_options import PdfPipelineOptions
                from docling.document_converter import DocumentConverter, PdfFormatOption
            except ImportError as e:  # pragma: no cover - depends on install
                raise RuntimeError(
                    "PDF/DOCX/XLSX parsing needs the 'ml' extra: uv sync --extra ml"
                ) from e
            # Phase 1 targets born-digital PDFs: OCR is off (no OCR model download,
            # much faster). Scanned PDFs yield no text and are reported as empty.
            opts = PdfPipelineOptions(do_ocr=self._ocr)
            self._converter = DocumentConverter(
                format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=opts)}
            )
        return self._converter

    def parse(self, data: bytes, media_type: str, title_hint: str) -> ParsedDocument:
        """See ``Parser.parse``."""
        from docling_core.types.doc import (
            SectionHeaderItem,
            TableItem,
            TextItem,
            TitleItem,
        )
        from docling_core.types.io import DocumentStream

        ext = {PDF: ".pdf", DOCX: ".docx", XLSX: ".xlsx"}[media_type]
        result = self._get_converter().convert(
            DocumentStream(name=f"document{ext}", stream=BytesIO(data))
        )
        doc = result.document

        title = title_hint
        headings: list[tuple[int, str]] = []
        sections: list[Section] = []
        cur_key: tuple[int | None, tuple[str, ...]] | None = None
        buf: list[str] = []

        def flush() -> None:
            if cur_key is not None and buf:
                page, path = cur_key
                sections.append(
                    Section(
                        text="\n\n".join(buf),
                        location=Location(page=page, heading_path=path),
                    )
                )
            buf.clear()

        for item, _level in doc.iterate_items():
            page = item.prov[0].page_no if getattr(item, "prov", None) else None
            if isinstance(item, TitleItem):
                if title == title_hint and item.text.strip():
                    title = item.text.strip()
                headings = [(0, item.text.strip())]
                continue
            if isinstance(item, SectionHeaderItem):
                lvl = int(getattr(item, "level", 1))
                text = item.text.strip()
                if title == title_hint and not headings and text:
                    title = text
                while headings and headings[-1][0] >= lvl:
                    headings.pop()
                headings.append((lvl, text))
                continue
            if isinstance(item, TableItem):
                text = item.export_to_markdown(doc=doc).strip()
            elif isinstance(item, TextItem):
                text = item.text.strip()
            else:
                continue
            if not text:
                continue
            key = (page, tuple(h for _, h in headings))
            if key != cur_key:
                flush()
                cur_key = key
            buf.append(text)
        flush()
        return ParsedDocument(title=title, sections=sections)
