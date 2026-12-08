"""Generate the extra PDF test data used for end-to-end verification.

The documents are fictional and belong to the same Halcyon Robotics demo world
as ``sample_data``. They deliberately exercise:

* several audiences (engineering, contractors, finance, HR),
* PDF parsing with headings and page citations,
* freshness (one document is older than the source's stale threshold),
* canary strings for leak checks.

Run with::

    uv run python scripts/generate_test_pdfs.py

The script is idempotent: it rewrites the PDFs and resets their modification
times relative to "now", so staleness is reproducible.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from pathlib import Path

from fpdf import FPDF

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "sample_data" / "docs"


@dataclass(frozen=True)
class Doc:
    """One generated PDF."""

    relative_path: str
    title: str
    age_days: int
    pages: list[list[tuple[str, list[str]]]] = field(default_factory=list)
    """Pages; each page is a list of (heading, paragraphs)."""


DOCUMENTS = [
    Doc(
        relative_path="products/atlas_api_release_notes_2027_q1.pdf",
        title="Atlas Fleet API v3.1 Release Notes",
        age_days=12,
        pages=[
            [
                (
                    "Release summary",
                    [
                        "Atlas Fleet API 3.1 ships on 17 February 2027 at 10:00 CET. "
                        "The release adds batch telemetry export and per-site OAuth2 "
                        "scopes. Read-only integrations need no customer action.",
                    ],
                ),
                (
                    "Breaking changes",
                    [
                        "The telemetry field battery_cycles is renamed to charge_cycles. "
                        "Clients older than atlasctl 2.8 must upgrade before the release "
                        "window. The legacy field remains readable until 31 March 2027.",
                    ],
                ),
                (
                    "New endpoints",
                    [
                        "GET /v3/fleets/{fleet_id}/health returns battery, dock and network "
                        "status for every robot in a fleet. Responses are cached for 60 "
                        "seconds so dashboards stay fast during large rollouts.",
                    ],
                ),
            ],
            [
                (
                    "Deprecations",
                    [
                        "POST /v2/scans is removed on 30 April 2027. Use POST /v3/scans "
                        "with the scan_batch_id field instead. The v2 endpoint starts "
                        "returning deprecation warnings on 1 March 2027.",
                    ],
                ),
                (
                    "Rollback procedure",
                    [
                        "Run atlasctl rollback --release v3.1.4 from the on-call laptop. "
                        "A rollback finishes within 15 minutes and does not delete "
                        "telemetry. Open an incident ticket if the rollback exceeds the "
                        "15-minute target.",
                    ],
                ),
                (
                    "Support",
                    [
                        "Ask in #atlas-api on Slack for questions about the new scopes. "
                        "Page the platform on-call engineer for production incidents.",
                    ],
                ),
                ("Verification", ["Internal marker: OC-CANARY-ATLAS-API."]),
            ],
        ],
    ),
    Doc(
        relative_path="products/field_service_contractor_guide.pdf",
        title="Field Service Contractor Guide 2027",
        age_days=25,
        pages=[
            [
                (
                    "Site access",
                    [
                        "Collect your badge at Gate B between 07:00 and 09:00. Wear a "
                        "high-visibility vest, safety shoes and safety glasses in all robot "
                        "areas. Contractors may not connect laptops to customer networks.",
                    ],
                ),
                (
                    "Servicing Kestrel robots",
                    [
                        "Only the Kestrel K2 is supported in the field. The Kestrel K1 "
                        "reached end of support on 31 December 2026; escalate K1 calls to "
                        "the engineering desk instead of visiting the site.",
                    ],
                ),
            ],
            [
                (
                    "Time reporting",
                    [
                        "Submit timesheets every Friday by 16:00 CET. The site lead must "
                        "approve them before Monday 12:00. Late timesheets are paid in the "
                        "next monthly cycle.",
                    ],
                ),
                (
                    "Emergencies",
                    [
                        "Call dispatch at +31 10 555 0199. Do not contact the customer "
                        "directly. If a robot blocks an aisle, switch it to manual mode and "
                        "mark the area with cones.",
                    ],
                ),
                ("Verification", ["Contractor marker: OC-CANARY-CONTRACTOR-GUIDE."]),
            ],
        ],
    ),
    Doc(
        relative_path="finance/pricing_and_discount_policy_2027.pdf",
        title="Pricing and Discount Policy 2027",
        age_days=400,
        pages=[
            [
                (
                    "List price changes",
                    [
                        "Hardware list prices increase by 6.5 percent on 1 January 2027. "
                        "Atlas software subscriptions rise by 3 percent. Existing "
                        "multi-year contracts keep their agreed price until renewal.",
                    ],
                ),
                (
                    "Discount authority",
                    [
                        "Account executives may approve up to 8 percent for Gold customers "
                        "and 4 percent for Standard customers. Platinum renewals may take "
                        "up to 12 percent. Any discount above 15 percent needs written "
                        "approval from the CFO.",
                    ],
                ),
            ],
            [
                (
                    "Renewal rules",
                    [
                        "A three-year renewal earns an additional 5 percent loyalty "
                        "discount. Discounts do not stack with promotional pricing. "
                        "Renewal quotes must be issued at least 60 days before the "
                        "contract end date.",
                    ],
                ),
                (
                    "Named exceptions",
                    [
                        "Keep Polder Foods at the 2026 price through 2027 because of the "
                        "logistics pilot. The exception is reviewed again in January 2028.",
                    ],
                ),
                ("Verification", ["Finance marker: OC-CANARY-PRICING."]),
            ],
        ],
    ),
    Doc(
        relative_path="hr/benefits_enrollment_2027.pdf",
        title="Benefits Enrollment Guide 2027",
        age_days=15,
        pages=[
            [
                (
                    "Enrollment window",
                    [
                        "The 2027 benefits window runs from 4 to 22 November 2026. Changes "
                        "made after 22 November require a qualifying life event. New "
                        "joiners have 30 days from their start date.",
                    ],
                ),
                (
                    "Health insurance",
                    [
                        "Choose the Basic or Plus plan. The company pays 80 percent of the "
                        "Basic premium and 65 percent of the Plus premium. Dependants can "
                        "be added at the employee's cost.",
                    ],
                ),
            ],
            [
                (
                    "Pension",
                    [
                        "The employer matches pension contributions up to 6 percent of base "
                        "salary. Employees may contribute up to 10 percent. The default "
                        "fund is the lifecycle fund.",
                    ],
                ),
                (
                    "Commuting and leave",
                    [
                        "The commuting allowance is EUR 0.23 per kilometre up to 30 "
                        "kilometres each way. The leave year is 27 days; the carry-over "
                        "limit is 5 days until 31 March.",
                    ],
                ),
                ("Verification", ["HR marker: OC-CANARY-BENEFITS."]),
            ],
        ],
    ),
]


def build_pdf(doc: Doc, destination: Path) -> None:
    """Write one multi-page PDF with a title and section headings."""
    pdf = FPDF(format="A4")
    pdf.set_auto_page_break(auto=True, margin=18)
    pdf.set_title(doc.title)

    for page_index, sections in enumerate(doc.pages):
        pdf.add_page()
        if page_index == 0:
            pdf.set_font("Helvetica", "B", 18)
            pdf.multi_cell(0, 10, text=doc.title, new_x="LMARGIN", new_y="NEXT")
            pdf.ln(4)
        for heading, paragraphs in sections:
            pdf.set_font("Helvetica", "B", 14)
            pdf.multi_cell(0, 8, text=heading, new_x="LMARGIN", new_y="NEXT")
            pdf.ln(1)
            pdf.set_font("Helvetica", size=11)
            for paragraph in paragraphs:
                pdf.multi_cell(0, 6, text=paragraph, new_x="LMARGIN", new_y="NEXT")
                pdf.ln(3)
            pdf.ln(2)

    destination.parent.mkdir(parents=True, exist_ok=True)
    pdf.output(str(destination))

    modified = time.time() - doc.age_days * 86_400
    os.utime(destination, (modified, modified))


def main() -> int:
    for doc in DOCUMENTS:
        destination = DOCS / doc.relative_path
        build_pdf(doc, destination)
        print(f"wrote {destination.relative_to(ROOT)} ({doc.age_days} days old)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
