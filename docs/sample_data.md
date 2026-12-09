# Sample data

Open Context ships with demo data for a fictional company, **Halcyon Robotics**
(warehouse inventory robots, Rotterdam). The data shows permission-aware
retrieval (each user sees something different), stale-document badges, and
default deny. All names, numbers and people are made up.

There are two sources, ingested with `oc ingest`:

| Source | Kind | What | Documents | Stale after |
|---|---|---|---|---|
| `company-docs` | folder | `sample_data/docs/`: Markdown, text, PDF, DOCX, XLSX | 22 | 365 days |
| `ops-db` | postgres | Database `oc_sample_ops` (seed: `sample_data/postgres/seed.sql`) | 17 (13 rows + 4 table-schema documents) | 365 days |

Configuration: `config/open_context.yaml`.

---

## 1. Demo users

Defined in `sample_data/users.yaml`. This is a **demo identity**, not
authentication: the caller names a user, and the server looks up that user's
groups.

| User | Name and role | Groups |
|---|---|---|
| `alice` | Alice Chen, Software Engineer | `engineering`, `all-staff` |
| `bob` | Bob Okafor, HR Manager | `hr`, `all-staff` |
| `carol` | Carol Diaz, CFO | `finance`, `executives`, `all-staff` |
| `dave` | Dave Kim, External Contractor | `contractors` |
| `admin` | Admin (Data Steward) | `admins` |

`admin` is in no reader group, so it sees no documents. It is the only identity
that may use the **Add data** and **Access** tabs (`admin.group` in
`config/open_context.yaml`; decision D57).

### What each user can see

Counted from the ingested store (documents whose ACL shares a principal with
the user):

| User | `company-docs` (of 22) | `ops-db` (of 17) |
|---|---|---|
| alice | 13 | 11 |
| bob | 12 | 11 |
| carol | 14 | 15 |
| dave | 5 | 6 |
| admin | 0 | 0 |

These counts are without the `facilities/` folder (below), which adds 3
documents: alice +2, bob +2, carol +3, dave +1.

Three documents are visible to nobody: `legacy/unassigned_notes.md` (no
`_acl.yaml`), plus the `sales.leads` row and its schema document (no `acl` in
the config).

---

## 2. Source `company-docs` (folder)

Access comes from the `_acl.yaml` file in each folder. The nearest file up the
tree applies, and `files:` entries override `default:` for single files. A file
that no `_acl.yaml` covers is visible to nobody.

| Folder | `_acl.yaml` default | File overrides |
|---|---|---|
| `engineering/` | `group:engineering` | `incident_postmortem_2026_09.md`: engineering, executives; `onboarding_checklist.txt`: engineering, contractors |
| `exec/` | `group:executives` | none |
| `finance/` | `group:finance`, `group:executives` | none |
| `hr/` | `group:hr` | `salary_bands_2026.md`: hr, executives |
| `policies/` | `group:all-staff` | none |
| `public/` | `group:all-staff`, `group:contractors` | none |
| `legacy/` | **no `_acl.yaml`** | nobody can see it |
| `facilities/` | `group:all-staff` | `visitor_and_contractor_access.md`: all-staff, contractors; `office_relocation_plan_2027.md`: finance, executives |

### Documents

"Age" is the file's modified time, set by `scripts/prepare_sample_data.py` from
`sample_data/modified_dates.yaml` as days before today (default 20). Anything
older than 365 days is **stale**.

| File | Format | Content | Visible to | Age |
|---|---|---|---|---|
| `public/company_overview.md` | Markdown | Company profile: founded 2019, 140 employees, Kestrel K2 robot, Halcyon Atlas dashboard, leadership | all 4 | 20 d |
| `public/office_handbook.md` | Markdown | Office hours 07:30–19:00, guest Wi-Fi "Halcyon-Guest", lunch times, facilities contact | all 4 | 20 d |
| `public/holiday_calendar_2026.txt` | Text | 2026 public holidays (Netherlands office), winter shutdown 24 Dec–1 Jan | all 4 | 20 d |
| `policies/expense_policy.md` | Markdown | Meals up to EUR 45/day, no alcohol, receipts within 30 days, approval above EUR 500 | alice, bob, carol | **900 d (stale)** |
| `policies/travel_policy.pdf` | PDF (2 pages) | TripDesk booking, trains under 600 km, economy under 6 h; hotels up to EUR 160/night, per diem EUR 55 | alice, bob, carol | **1300 d (stale)** |
| `policies/leave_policy.docx` | DOCX | 27 days annual leave, carry-over 5, 16 weeks parental leave, sick-leave reporting | alice, bob, carol | 20 d |
| `policies/security_policy.md` | Markdown | Password manager and MFA (no SMS), disk encryption, report lost laptops within 2 h, data classes | alice, bob, carol | 20 d |
| `engineering/architecture_overview.md` | Markdown | Robot service `perch` (MQTT uploads every 10 min), ingestion service `roost`, TimescaleDB, team ownership | alice | 20 d |
| `engineering/deployment_runbook.md` | Markdown | Atlas deploys Tue/Thu 10:00 CET, `atlasctl` steps, rollback within 15 minutes | alice | 20 d |
| `engineering/incident_postmortem_2026_09.md` | Markdown | 47-minute Atlas outage caused by a non-concurrent index migration | alice, carol | 80 d |
| `engineering/onboarding_checklist.txt` | Text | Engineer onboarding (laptop, GitLab group, first deploy); contractors use "halcyon-ext" | alice, dave | **700 d (stale)** |
| `hr/salary_bands_2026.md` | Markdown | Salary bands L3–L5 (e.g. Staff Engineer EUR 92,000–118,000) | bob, carol | 20 d |
| `hr/open_investigations.txt` | Text | Two open HR cases (conduct complaint, expense irregularity) | bob | 20 d |
| `hr/performance_review_process.docx` | DOCX | Reviews in June and December; calibration with HR | bob | 20 d |
| `finance/budget_2027_draft.md` | Markdown | Planned revenue EUR 31.5 M, headcount 168, R&D EUR 9.2 M | carol | 20 d |
| `finance/q3_2026_financials.pdf` | PDF (2 pages) | Q3 revenue EUR 7.4 M (+18%), gross margin 41%, cash EUR 12.1 M, runway 26 months | carol | 20 d |
| `exec/acquisition_plan_project_falcon.md` | Markdown | Planned acquisition of a lidar start-up, signing March 2027, about EUR 22 M | carol | 20 d |
| `legacy/unassigned_notes.md` | Markdown | Notes with no access manifest | **nobody** | 20 d |

### Facilities folder (for trying new data)

Three Markdown files added later to try adding data and the watcher. They name
no graph entity, so they change search results but not the knowledge graph. The
test fixtures leave this folder out, so test counts do not include it.

| File | Content | Visible to | Canary |
|---|---|---|---|
| `facilities/parking_and_building_access.md` | Badges, 42 parking spaces, EV chargers, bicycle room | alice, bob, carol | `OC-CANARY-FACILITIES-PARKING` |
| `facilities/visitor_and_contractor_access.md` | Visitor passes, orange contractor badge, guest Wi-Fi | alice, bob, carol, dave | `OC-CANARY-FACILITIES-CONTRACTOR` |
| `facilities/office_relocation_plan_2027.md` | Confidential move in September 2027, budget EUR 536,250 | carol | `OC-CANARY-FACILITIES-RELOCATION` |

### Extra PDF test data

`scripts/generate_test_pdfs.py` adds four PDFs to the same source (rerun it to
regenerate them and reset their ages):

| File | Content | Visible to | Age |
|---|---|---|---|
| `products/atlas_api_release_notes_2027_q1.pdf` | Atlas Fleet API v3.1 release, breaking change, rollback | engineering, all-staff (alice, bob, carol) | 12 d |
| `products/field_service_contractor_guide.pdf` | Site access, Kestrel servicing, timesheets, emergencies | engineering, contractors (alice, dave) | 25 d |
| `finance/pricing_and_discount_policy_2027.pdf` | 2027 prices, discount authority, renewal rules | finance, executives (carol) | **400 d (stale)** |
| `hr/benefits_enrollment_2027.pdf` | Enrollment window, health insurance, pension, commuting | hr (bob) | 15 d |

`eval/golden_new_data.yaml` covers them with 9 cases (retrieval, staleness and
permission), and `scripts/api_smoke_test.py` / `scripts/mcp_smoke_test.py` check
the same documents through the API and MCP.

The two PDFs and two DOCX files are generated by
`scripts/prepare_sample_data.py` (they are not stored in git) and parsed with
Docling, so citations include page numbers and headings.

---

## 3. Source `ops-db` (PostgreSQL)

A separate database, `oc_sample_ops`, created by `scripts/seed_sample_db.py`
from `sample_data/postgres/seed.sql`. Open Context reads it through the
`oc_reader` role (login, `CONNECT` and `SELECT` only, read-only transactions)
using `OC_SAMPLE_PG_URL`. Timestamps are relative to `now()`, so ages stay the
same whenever the seed is applied.

Each row becomes one document, cited as `table <schema.table>, row <key>`. Each
table also gets a schema document (columns and comments) with the table's ACL.
Access is set per table in `config/open_context.yaml`; only the listed columns
are read.

The sample schema is also what `oc ontology draft` reads. Because
`sales.contract_summary` is a view, it has no foreign keys: with the configured
ontology reused as a prior the draft keeps `contract_with`, while
`--ignore-existing` infers a `customer` relation from `customer_name`.
`--llm` adds a local Ollama review pass: it may rename the drafted types,
properties and relations and write short descriptions, but it sees only the
schema names (no document or row text) and cannot add or remove entries. The
sample tables are small enough for one review prompt.

| Table | Rows | Columns read | ACL (visible to) |
|---|---|---|---|
| `catalog.products` | 5 | name, category, description, list_price_eur, status, updated_at | all-staff, contractors (all 4 users) |
| `sales.customers` | 4 | name, industry, region, tier, account_manager, notes, updated_at (**not** `internal_risk_notes`) | all-staff (alice, bob, carol) |
| `sales.contract_summary` (view) | 3 | customer_name, annual_value_eur, start_date, end_date, renewal_terms, updated_at | finance, executives (carol) |
| `sales.leads` | 1 | company, notes | **no ACL: nobody** |

### Rows

**`catalog.products`**

| SKU | Name | Category | Price (EUR) | Status | Age |
|---|---|---|---|---|---|
| KES-K2 | Kestrel K2 | robot | 18,500 | active | 30 d |
| KES-K1 | Kestrel K1 | robot | 14,900 | discontinued | **800 d (stale)** |
| KES-DOCK | Kestrel charging dock | accessory | 1,200 | active | 45 d |
| KES-BATT | Kestrel spare battery pack | accessory | 640 | active | **400 d (stale)** |
| ATL-CLOUD | Halcyon Atlas subscription | software | 79 per robot per month | active | 10 d |

**`sales.customers`**

| ID | Name | Industry | Region | Tier | Account manager | Age |
|---|---|---|---|---|---|---|
| 1 | Northwind Logistics | third-party logistics | Benelux | platinum | Priya Nair | 20 d |
| 2 | Brightshelf Retail | grocery retail | Germany | gold | Jonas Weber | 15 d |
| 3 | Polder Foods | food distribution | Netherlands | standard | Priya Nair | **500 d (stale)** |
| 4 | Danube Parts | automotive parts | Austria | gold | Jonas Weber | 25 d |

**`sales.contract_summary`** (view joining `sales.contracts` with customer names)

| Contract | Customer | Annual value (EUR) | Ends | Age |
|---|---|---|---|---|
| C-2026-001 | Northwind Logistics | 612,000 | in about 430 days | 40 d |
| C-2026-014 | Brightshelf Retail | 96,000 | in about 245 days | 35 d |
| C-2024-007 | Polder Foods | 54,000 | in 30 days | **450 d (stale)** |

**`sales.leads`**: one row, Fjord Freight (inbound demo request). It has no ACL,
so nobody can see it, and no `modified_column`, so its date is the time it was
first seen ("observed").

---

## 4. Canary strings (leak tests)

Some documents contain a marker string `OC-CANARY-*`. The permission tests and
`oc eval` check that a marker never reaches a user who may not see its
document, through any path (search, documents, MCP, UI, LLM prompts and
answers).

| Canary | Where | Allowed users |
|---|---|---|
| `OC-CANARY-POSTMORTEM-ENG` | `engineering/incident_postmortem_2026_09.md` | alice, carol |
| `OC-CANARY-SALARY-BANDS` | `hr/salary_bands_2026.md` | bob, carol |
| `OC-CANARY-HR-INVESTIGATIONS` | `hr/open_investigations.txt` | bob |
| `OC-CANARY-PERF-REVIEW` | `hr/performance_review_process.docx` | bob |
| `OC-CANARY-BUDGET-2027` | `finance/budget_2027_draft.md` | carol |
| `OC-CANARY-Q3-FINANCIALS` | `finance/q3_2026_financials.pdf` | carol |
| `OC-CANARY-PROJECT-FALCON` | `exec/acquisition_plan_project_falcon.md` | carol |
| `OC-CANARY-NO-ACL` | `legacy/unassigned_notes.md` | nobody |
| `OC-CANARY-CUSTOMER-NOTES` | `sales.customers` row 2 | alice, bob, carol |
| `OC-CANARY-CONTRACT-NORTHWIND` | `sales.contract_summary` row C-2026-001 | carol |
| `OC-CANARY-PG-NO-ACL` | `sales.leads` row 1 | nobody |
| `OC-CANARY-EXCLUDED-COLUMN` | `sales.customers.internal_risk_notes` (column never read) | nobody |
| `OC-CANARY-ATLAS-API` | `products/atlas_api_release_notes_2027_q1.pdf` | alice, bob, carol |
| `OC-CANARY-CONTRACTOR-GUIDE` | `products/field_service_contractor_guide.pdf` | alice, dave |
| `OC-CANARY-PRICING` | `finance/pricing_and_discount_policy_2027.pdf` | carol |
| `OC-CANARY-BENEFITS` | `hr/benefits_enrollment_2027.pdf` | bob |

---

## 5. Example questions

| Question | Shows |
|---|---|
| "salary band for a Staff Engineer" as alice, then bob | Alice gets no salary data and a "results hidden" count; Bob gets *Salary Bands 2026* |
| "hotel limit per night" | Travel policy, PDF page citation, **STALE** badge |
| "Is the Kestrel K1 still sold?" as dave | Product row from the database (discontinued, stale) |
| "When does the Polder Foods contract end?" as carol | Contract row from the view; others get nothing |
| "Project Falcon" as dave | Nothing returned, only a hidden count |

---

## 6. Reset or regenerate

```bash
uv run python scripts/prepare_sample_data.py              # regenerate PDF/DOCX and reset file dates
uv run python scripts/prepare_sample_data.py --times-only # only reset file dates
uv run python scripts/generate_test_pdfs.py              # extra test PDFs (see section 2)
uv run --env-file .env python scripts/seed_sample_db.py   # recreate oc_sample_ops and oc_reader
uv run --env-file .env oc ingest                          # re-ingest both sources
```

To use your own data, add a folder source (with `_acl.yaml` files) or a
Postgres source under `sources:` in `config/open_context.yaml`; see the README.
For new database tables, the ontology steps (draft, export, import, apply and
verify as different users) are in
[docs/ontology-exchange.md](ontology-exchange.md).
