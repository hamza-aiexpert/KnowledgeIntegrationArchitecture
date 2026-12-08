"""Docling-backed parsing of the generated PDF/DOCX samples (opt-in: OC_RUN_ML=1)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from open_context.core.parsers.docling_parser import DOCX, PDF, XLSX, DoclingParser

pytestmark = [
    pytest.mark.ml,
    pytest.mark.skipif(os.environ.get("OC_RUN_ML") != "1", reason="set OC_RUN_ML=1 to run"),
]
DOCS = Path(__file__).resolve().parents[2] / "sample_data" / "docs"


@pytest.fixture(scope="module")
def parser() -> DoclingParser:
    return DoclingParser()


def test_pdf_sections_carry_page_numbers(parser: DoclingParser) -> None:
    path = DOCS / "policies" / "travel_policy.pdf"
    if not path.exists():
        pytest.skip("run scripts/prepare_sample_data.py first")
    doc = parser.parse(path.read_bytes(), PDF, "travel policy")
    pages = {s.location.page for s in doc.sections}
    assert pages == {1, 2}
    hotel = next(s for s in doc.sections if "160" in s.text)
    assert hotel.location.page == 2


def test_docx_sections_carry_heading_paths(parser: DoclingParser) -> None:
    path = DOCS / "policies" / "leave_policy.docx"
    if not path.exists():
        pytest.skip("run scripts/prepare_sample_data.py first")
    doc = parser.parse(path.read_bytes(), DOCX, "leave policy")
    assert doc.title == "Leave Policy"
    parental = next(s for s in doc.sections if "16 weeks" in s.text)
    assert parental.location.heading_path[-1] == "Parental leave"


def test_xlsx_tables_become_sections(parser: DoclingParser, tmp_path: Path) -> None:
    openpyxl = pytest.importorskip("openpyxl")
    path = tmp_path / "party budget.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["Category", "Estimated", "Actual"])
    ws.append(["Photography", 2950, 2950])
    wb.save(path)

    doc = parser.parse(path.read_bytes(), XLSX, "party budget")
    text = "\n".join(s.text for s in doc.sections)
    assert "Photography" in text
    assert "2950" in text
    assert {s.location.page for s in doc.sections} == {1}
