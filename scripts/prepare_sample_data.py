"""Generate the binary sample documents (PDF, DOCX) and set reproducible file times.

Usage: uv run python scripts/prepare_sample_data.py [--docs sample_data/docs] [--times-only]

Generating needs the dev dependencies (fpdf2, python-docx); ``--times-only`` only
resets file times (staleness is relative to now), so it needs neither. Safe to re-run.
"""

from __future__ import annotations

import argparse
import os
import time
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent

TRAVEL_POLICY_PAGES = [
    (
        "Travel Policy",
        [
            "Booking: all business travel must be booked through the TripDesk portal.",
            "Trains are preferred for journeys under 600 km.",
            "Economy class is required for flights under 6 hours.",
        ],
    ),
    (
        "Hotels and per diem",
        [
            "Hotel nights are reimbursed up to EUR 160 per night in Europe.",
            "The travel per diem is EUR 55 per day.",
        ],
    ),
]

Q3_PAGES = [
    (
        "Q3 2026 Financial Summary (Confidential)",
        [
            "Reference: OC-CANARY-Q3-FINANCIALS.",
            "Q3 2026 revenue was EUR 7.4 million, up 18 percent year over year.",
            "Gross margin was 41 percent.",
        ],
    ),
    (
        "Cash and runway",
        [
            "Cash at the end of Q3 2026 was EUR 12.1 million.",
            "Runway at the current burn rate is 26 months.",
        ],
    ),
]

LEAVE_POLICY = [
    ("Leave Policy", 0),
    ("Annual leave", 1),
    ("Full-time employees receive 27 days of paid annual leave per year.", -1),
    ("Up to 5 unused days can be carried over to the next year.", -1),
    ("Parental leave", 1),
    ("Parents receive 16 weeks of fully paid parental leave.", -1),
    ("Sick leave", 1),
    ("Report sickness to your manager before 09:00 on the first day.", -1),
]

PERF_REVIEW = [
    ("Performance Review Process", 0),
    ("Cycle", 1),
    ("Performance reviews happen twice a year, in June and December.", -1),
    ("Calibration", 1),
    ("Managers calibrate ratings with HR before results are shared.", -1),
    ("Internal reference: OC-CANARY-PERF-REVIEW.", -1),
]


def write_pdf(path: Path, pages: list[tuple[str, list[str]]]) -> None:
    """Write a simple multi-page PDF, one heading + paragraphs per page."""
    from fpdf import FPDF

    pdf = FPDF()
    for heading, paras in pages:
        pdf.add_page()
        pdf.set_font("Helvetica", style="B", size=16)
        pdf.multi_cell(0, 10, heading, new_x="LMARGIN", new_y="NEXT")
        pdf.set_font("Helvetica", size=11)
        for p in paras:
            pdf.multi_cell(0, 7, p, new_x="LMARGIN", new_y="NEXT")
            pdf.ln(2)
    pdf.output(str(path))


def write_docx(path: Path, items: list[tuple[str, int]]) -> None:
    """Write a DOCX; level >= 0 is a heading level, -1 a paragraph."""
    from docx import Document as DocxDocument

    doc = DocxDocument()
    for text, level in items:
        if level >= 0:
            doc.add_heading(text, level=level)
        else:
            doc.add_paragraph(text)
    doc.save(str(path))


def set_times(docs: Path, manifest: Path) -> None:
    """Set every sample file's mtime from the days-ago manifest."""
    spec = yaml.safe_load(manifest.read_text(encoding="utf-8"))
    default_days = int(spec["default_days_ago"])
    overrides: dict[str, int] = {k: int(v) for k, v in (spec.get("files") or {}).items()}
    now = time.time()
    for f in sorted(docs.rglob("*")):
        if not f.is_file() or f.name == "_acl.yaml":
            continue
        rel = f.relative_to(docs).as_posix()
        ts = now - overrides.get(rel, default_days) * 86400
        os.utime(f, (ts, ts))
        print(f"  {rel}: {overrides.get(rel, default_days)} days ago")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--docs", type=Path, default=ROOT / "sample_data" / "docs")
    ap.add_argument("--times-only", action="store_true", help="only reset file times")
    args = ap.parse_args()
    docs: Path = args.docs
    if args.times_only:
        print("Setting modified times:")
        set_times(docs, docs.parent / "modified_dates.yaml")
        return
    write_pdf(docs / "policies" / "travel_policy.pdf", TRAVEL_POLICY_PAGES)
    write_pdf(docs / "finance" / "q3_2026_financials.pdf", Q3_PAGES)
    write_docx(docs / "policies" / "leave_policy.docx", LEAVE_POLICY)
    write_docx(docs / "hr" / "performance_review_process.docx", PERF_REVIEW)
    print("Generated PDF/DOCX samples. Setting modified times:")
    set_times(docs, docs.parent / "modified_dates.yaml")


if __name__ == "__main__":
    main()
