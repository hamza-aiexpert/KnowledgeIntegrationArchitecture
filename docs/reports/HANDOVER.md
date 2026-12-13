# Open Context: MVP handover (Phase 1)

State as of 2026-12-10: commits on `main` up to `2832912`, plus uncommitted
changes in the working tree (skipping unchanged documents on re-ingest, the
ingest debug banner, and automatic ontology updates without a UI button:
D58–D60).
Everything below describes code that exists in this repository. Where something
was not built or not verified, it says so.

Related documents:
- [USER_GUIDE.md](../guides/USER_GUIDE.md): how to start, use and extend it;
- [ARCHITECTURE.md](../architecture/ARCHITECTURE.md): how it works, with diagrams of every data flow;
- [README.md](../../README.md): overview and setup;
- [decisions.md](../architecture/decisions.md): 63 design decisions, D1–D63;
- [ontology-exchange.md](../guides/ontology-exchange.md): OWL export/import, testing and new data;
- [sample_data.md](../guides/sample_data.md), [eval_results.md](eval_results.md).

---

## 1. What the MVP is

A self-hostable context layer. It ingests company documents and database rows,
stores them as passages with provenance (source, URI, citation location,
modification and ingest time) and an access-control list, and serves
permission-filtered hybrid search to:

- agents, over **MCP** (official MCP Python SDK v2);
- programs, over an **HTTP API** (FastAPI);
- people, through a **Gradio UI**;
- operators, through the **`oc` CLI** (ingest, search, eval).

All four go through one core class, `ContextService`
(`src/open_context/core/service.py`). The MCP server and the UI are HTTP
clients of the API; they contain no access logic. (The UI's former propose
button was removed in D60; the watcher now proposes and applies.)

## 2. Status at handover

| Area | Status |
|---|---|
| Phase 1 slices 1–9 | Built and committed locally (9 slice commits, then the graph, watch, drafting and docs changes) |
| Tests | 590 collected: 587 pass, 3 skipped (Docling tests, opt-in with `OC_RUN_ML=1`); run on 2026-12-11 with the test database on a clean checkout plus the D63 changes (the sample data must match git: a deleted sample file or an auto-extended `config/ontology.yaml` fails the fixture checks) |
| Lint / format / types | `ruff check`, `ruff format --check`, `mypy --strict`: clean |
| Eval (real model) | 37/37 cases, hit@5 27/27, MRR 0.948, **0 permission violations** |
| uv (non-Docker) path | Run live: API, MCP over streamable HTTP, UI, ingest, eval |
| Docker path | `Dockerfile` and `docker-compose.yml` written; **end-to-end run not yet verified** (D42) |
| Git remote / CI | **No git remote is configured.** `.github/workflows/ci.yml` exists but has never run |
| Ontology and knowledge graph (added after Phase 1) | Built (D47–D49): YAML ontology, graph built at ingest, permission-filtered API/MCP/UI. Run live on the sample data (14 entities, 7 relations, 13 mentions, 0 issues) |
| Automatic re-ingest (added after Phase 1) | Built (D50): `oc watch` re-ingests a source when its files, rows or config change, and rebuilds the graph; started by the launcher |
| Ontology drafts (added after Phase 1) | Built (D51, D52): `oc ontology draft` introspects the configured Postgres tables and writes a validated candidate YAML; never applied automatically. `--llm` adds an optional local-Ollama naming/description review |
| OWL/Turtle exchange (added after Phase 1) | Built (D53): `oc ontology export` writes OWL/Turtle for TrustGraph/Protégé; `oc ontology import` merges an edited file into a candidate draft. Import needs the optional `trustgraph` extra; nothing at request time depends on TrustGraph |
| Ontology proposals from new documents (added after Phase 1) | Built (D54): `oc ontology propose` sends only chunks not proposed before (content hashes in `ontology_proposal_state`) to local Ollama and writes a validated candidate (`ontology.proposed.yaml`). `graph.proposal.enabled` makes `oc watch` run it after a re-ingest. Never applied; proposed types have no mapping, so they build no entities until a source table maps to them |
| UI ontology diagram (added after Phase 1) | Built (D55): the **Knowledge graph** tab draws the caller's visible ontology as SVG from `GET /v1/graph/schema`. Its propose button was removed in D60 |
| Automatic ontology updates | Built (D60): with `graph.proposal.auto_apply` (on in the sample config) the watcher adds proposed types and relations to `ontology.yaml` (add-only, validated, backup in `config/ontology_backups/`); the API reloads the changed file |
| Entities from documents (prototype) | Built (D61), off by default: with `graph.extraction.enabled` the watcher (or `oc graph extract`) asks local Ollama for entities of the types no table builds (e.g. `Designer`, `Project`), checks them against the ontology and the text, stores them per document (`graph_extractions`, migration 007) and adds them to the graph with that document as the only source, so they follow its ACL. Run live with `qwen2.5:7b` on a designers file: 3 designers, 3 projects, 4 relations, about a minute per document |
| TrustGraph extraction engine (prototype) | Built (D63), off by default: `graph.extraction.engine: trustgraph` sends due documents to a local TrustGraph 2.11.9 (Cassandra, Qdrant, Pulsar, Garage; `deploy/trustgraph/`), one collection per ACL; its triples come back through provenance and pass the D61 checks. Run live on the three demo designer files with OpenAI behind TrustGraph: 17 entities, 6 relations in the graph, 109–114 s; the budget's entity visible to Carol only, nothing to Dave |
| Spreadsheet ingestion (added after Phase 1) | Built (D56): `.xlsx` files in a folder source are parsed by Docling into Markdown tables and become searchable/answerable documents with normal ACLs and freshness (e.g. the party budget answers "photography $2,950"). They add no graph entities; the graph still needs Postgres mappings (D54) |
| Admin data and access tabs (added after Phase 1) | Built (D57), then simplified: **Add data** uploads a file into a folder source (readers pre-ticked from the folder) and **Access** changes who can read the whole folder or one file, one change at a time: **Check the change** lists who will gain or lose which files, then **Yes, save** (version check and backup). Only the `admins` group (demo user `admin`, who reads no documents) may use them; everyone else gets 403/view-only. Changes are ingested by `oc watch` |
| LLM answers (added after Phase 1) | Built (D44, D46): local Ollama or OpenAI. Run live against Ollama `qwen2.5:7b` and OpenAI `gpt-4.1-mini` |
| Settings tab | Built (D62): admins switch Ollama / OpenAI / off and allow document text to go to the model; saved in `config/runtime_settings.yaml` (gitignored), picked up without restarts. **This machine is set to OpenAI `gpt-4.1-mini` with documents allowed** (user's choice, for speed) and `graph.extraction.enabled: true` |

### 2.1 Work completed, in order

Commits on `main` up to `2832912`, then this documentation update.

| Stage | What was built | Commits / decisions |
|---|---|---|
| **Phase 1: core** | Folder ingestion (parsers, chunker, embedder, pgvector store); hybrid search with citations, freshness and in-query ACL filtering; access policy, hidden counts, document reads and the first leak suite; `ContextService` with audit and feedback behind FastAPI | Slices 1–4 (`69c90df`–`8308409`), D1–D22 |
| **Phase 1: access** | MCP server and Gradio UI as thin API clients; read-only PostgreSQL connector with per-table ACLs | Slices 5–7 (`7956373`–`bd24100`), D23–D34 |
| **Phase 1: quality and packaging** | Golden eval with permission-violation checks (`oc eval`); Docker stack and local-only hardening; handover document | Slices 8–9, `94d2504`, D35–D43 |
| **Answers** | Cited answers from a local LLM fed only permitted passages; an OpenAI provider (present, not configured) | `b824427`, `41f79a1`, D44–D46 |
| **Docs and tooling** | Sample-data guide; research answers with open-source tools; student and developer decks; one-click Windows launcher | `d4d7119`, `c097a8f`, `5fdb2ab`, `fc9a2af` |
| **Knowledge graph** | YAML ontology; graph built at ingest; entities/relations visible only if every source is; API, MCP and UI access | `ebf753e`, D47–D49 |
| **Automatic re-ingest** | `oc watch` detects changed files, rows and config and re-ingests; launcher starts it | `f0cc7fc`, D50 |
| **Ontology authoring** | Draft from the database schema, optional local-LLM naming review; OWL/Turtle exchange with TrustGraph/Protégé and its testing guide | `d679177`–`2b48a02`, D51–D53 |
| **Ontology from new data, docs** | Ontology proposals from new documents (CLI, watcher, UI button); ontology diagram in the UI; `.xlsx` ingestion; four extra test PDFs with their golden set; API/MCP smoke-test scripts; UI walkthrough recording; user guide and architecture docs | `f2325f5`, `6b4905c`, `86c2bc6`, D54–D56 |
| **Ingest speed and status** | Re-ingest skips unchanged documents (D58); a missing file's ACL rule no longer blocks saving its folder (D57); a debug banner shows what ingestion is doing (D59, `core/ingest/activity.py`, `GET /v1/status/ingest`, migration 006); the watcher applies ontology proposals and the UI propose button is gone (D60) | D58–D60 (not committed yet) |
| **Admin data and access** | Admin **Add data** and **Access** tabs over `/v1/admin/*` (`core/folder_admin.py`), `admin` demo user, `facilities/` sample folder; then the tabs were simplified (one reader list, one change at a time, check then save; layout in `ui/admin_tabs.py`) | `ce2d120`, `2832912`, D57 |

## 3. Architecture

The full explanation, with a diagram for each flow, is in
[ARCHITECTURE.md](../architecture/ARCHITECTURE.md). In short:

```
 people ─► Gradio UI (oc ui :7860) ─┐
 agents ─► MCP server (oc mcp :8001)┼─► HTTP API (oc api :8000) ─► ContextService
 programs ──────────────────────────┘                              identity → principals,
 operator ─► oc CLI / launcher (ingest, watch, graph, ontology,    validation, audit,
             eval, search)                                         feedback, answers
                                                                        │
                    HybridRetriever · DocumentReader · GraphReader · Ollama (local)
                                                                        │
                PostgreSQL 17 + pgvector: documents, chunks (ACL, vector, full text),
                graph tables, audit, feedback, ingest and proposal state
                                                                        ▲
        IngestPipeline (Connector → Parser → Chunker → Embedder → PgStore) → GraphBuilder
        driven by `oc ingest` or by `oc watch` when a source changes
        Connectors: FolderConnector (_acl.yaml), PostgresConnector (read-only, per-table ACL)
```

- Every content-returning query filters by ACL **inside SQL**: passages by
  overlap with the caller's principals, graph items only if the caller may read
  **every** source document (D48).
- The UI and MCP server are thin API clients with no settings of their own.
- `oc search` and `oc ingest` use the core components directly (so they are
  not audited). `oc eval` calls `ContextService` (channel `eval`), like the API.

**Interfaces** (`src/open_context/core/interfaces.py`, `typing.Protocol`):
`Connector`, `Parser`, `Embedder`, `DocumentStore`, `Retriever`,
`AccessPolicy`, `DocumentReader`. Implementations:

| Interface | Implementation(s) |
|---|---|
| Connector | `FolderConnector` (`connectors/folder.py`), `PostgresConnector` (`connectors/postgres.py`) |
| Parser | `MarkdownParser`, `PlainTextParser`, `HTMLTextParser` (`parsers/text.py`), `DoclingParser` for PDF/DOCX/XLSX, OCR off (`parsers/docling_parser.py`) |
| Embedder | `SentenceTransformerEmbedder` (`BAAI/bge-small-en-v1.5`, 384-d), `FakeEmbedder` (deterministic hashing; tests and offline dev) |
| DocumentStore | `PgStore` (`store/pg_store.py`) |
| Retriever | `HybridRetriever` (`retrieval/hybrid.py`) |
| AccessPolicy | `PrincipalOverlapPolicy` (`core/policy.py`) |
| DocumentReader | `PgDocumentReader` (`retrieval/documents.py`) |

## 4. Repository map

```
src/open_context/
  cli.py                 `oc` entry point
  api/app.py             FastAPI app
  api_client.py          sync (UI) and async (MCP) API clients
  mcp_server/server.py   MCP server
  ui/app.py, views.py    Gradio UI (served via FastAPI mount)
  ui/admin_tabs.py,      Add data and Access tabs (admin only): layout/events,
     admin_views.py        and formatting of the /v1/admin/* responses
  net.py                 Host-header allow-lists (API, UI, MCP)
  eval/                  golden-set models, runner, report table
  core/
    models.py            domain models (Chunk, SearchHit, Citation, Freshness, ...)
    interfaces.py        Protocols listed above
    config.py            YAML + env settings (folder and postgres sources)
    identity.py          demo user directory (YAML)
    policy.py            principal validation and overlap policy
    service.py           ContextService
    folder_admin.py      admin uploads and _acl.yaml changes (checks, preview, backup)
    audit.py, feedback.py
    connectors/          folder, postgres
    parsers/             text, docling, registry
    embeddings/          sentence-transformers, fake
    ingest/              chunker, pipeline
    ontology.py          ontology model, validation against the source config
    ontology_draft.py    schema introspection, candidate generation, optional LLM review
    ontology_propose.py  candidate types/relations from new chunks, local Ollama
    ontology_owl.py      OWL/Turtle export (dependency-free) and merge-back import
    graph/               graph builder and permission-aware reader
    retrieval/           hybrid search, document reader, source status
    store/               db pool, PgStore, SQL migrations 001–005
config/open_context.yaml   the main config file
config/ontology.yaml       entity types, relations and table mappings
deploy/trustgraph/         README for the optional external TrustGraph stack (not in compose)
sample_data/               users.yaml (incl. admin), docs/ (+ _acl.yaml), postgres/seed.sql, modified_dates.yaml
eval/golden.yaml           37 golden cases
scripts/                   prepare_sample_data.py, seed_sample_db.py, warm_models.py
tests/                     unit, integration, permissions, api, mcp, ui, eval
Dockerfile, docker-compose.yml, .dockerignore, .env.example, .github/workflows/ci.yml
```

Size: about 6,900 lines of Python in `src/`, 4,000 in `tests/`.

## 5. Features as implemented

### Ingestion
- **Folder source.** `.md`, `.markdown`, `.txt`, `.html`, `.htm`, `.pdf`,
  `.docx`, `.xlsx` (sheets become Markdown tables). The ACL comes from the
  nearest `_acl.yaml`; `files:` entries override
  `default:` in the same folder. A file with no manifest gets an empty ACL
  (nobody). A malformed manifest aborts the run.
- **PostgreSQL source.** One document per selected row (`column: value`
  lines), plus one schema document per table or view. Reads run in one `READ
  ONLY`, `REPEATABLE READ` transaction with a `statement_timeout`. Only the
  configured columns are selected; `where_equals` filters rows and `row_limit`
  caps them. The ACL is per table, default deny. The connection string comes from
  the environment variable named by `dsn_env`. A missing table or column aborts
  the run.
- **Chunking.** Character-based, never across sections (default 1200 chars,
  150 overlap).
- **Re-ingest.** Each run is a full snapshot: each document and its chunks are
  replaced atomically (ACL included), and documents no longer in the source are
  removed. A document that fails is removed rather than left at its old ACL. A
  connector error aborts the run without removing anything. Every document is
  re-parsed and re-embedded on every run.
- **Freshness.** `source_modified_at` comes from the file mtime or the
  configured `modified_column`. Otherwise it is "observed": it keeps the
  previous value while the content hash is unchanged. `is_stale` is computed
  at query time against the source's `stale_after_days`.

### Retrieval
- One SQL statement: pgvector cosine search (HNSW, `hnsw.iterative_scan =
  strict_order`, `ef_search` 100) and Postgres full-text search (`english`,
  OR of stemmed terms, `ts_rank_cd`), each taking 50 candidates, fused with
  reciprocal-rank fusion (k = 60).
- The ACL filter (`chunks.acl && principals`) is inside both candidate lists,
  and is checked again on the final join.
- Optional **hidden count**: a second statement ranks without the ACL and
  returns only the number of top-k results the caller cannot see
  (`retrieval.report_hidden_count`, default on).
- Each hit: chunk text, `citation` (source id, URI, document id and title,
  location: page, heading path, table, row key; display label) and `freshness`
  (modified, ingested, age in days, threshold, `is_stale`).
- `get_document`: all permitted passages of one document. Missing and
  forbidden both return "not found".

### Identity, policy, audit, feedback
- Demo users and groups in `sample_data/users.yaml`. Groups are always
  resolved server-side; principals are `user:<id>` and `group:<id>`.
- Every call that reaches `ContextService` writes an `audit_log` row: user,
  principals, action, channel, query or target, returned ids, hidden count,
  status, duration. This includes unknown users, invalid input caught by the
  service, not-found and errors. If the audit write fails, the call fails.
- **Not audited:**
  - API requests rejected before they reach the service (missing `X-OC-User`
    header, request bodies that fail FastAPI schema validation, such as an empty
    query or `k` out of range, and disallowed `Host` headers);
  - MCP calls rejected by the MCP tool's own argument validation;
  - `oc search` and `oc ingest`, which use the core components directly.
- Feedback (+1/−1, optional comment up to 2000 chars) is accepted only for a
  chunk the caller can see, and stores a snapshot (document, source, chunk
  hash). Feedback is stored; **it is not used in ranking.**

### HTTP API (`oc api`, default `127.0.0.1:8000`)

Identity header `X-OC-User` (required except for `/health` and
`/v1/demo-users`). Optional `X-OC-Client` channel label.

| Method and path | Purpose |
|---|---|
| `GET /health` | Liveness |
| `GET /v1/demo-users` | Demo identities for the selector |
| `POST /v1/search` | `{query (1–1000 chars), k (1–50, default 8)}` → hits + `hidden_count` |
| `POST /v1/answer` | `{query, k (1–20, default 6)}` → `status`, `text` with `[n]`, `cited`, numbered `sources`; 503 if the LLM is off or failing |
| `GET /v1/documents/{id}` | Permitted passages of one document; 404 if missing or forbidden |
| `POST /v1/feedback` | `{chunk_id, rating: up/down, comment?, query?}` → 201 |
| `GET /v1/sources` | Sources with counts limited to documents the caller can read |
| `GET /v1/audit?limit=` | The caller's own audit entries (1–200, default 50) |
| `POST /v1/entities/search` | `{query (1–1000), type?, k (1–50, default 10)}` → visible entities + `hidden_count` |
| `GET /v1/entities/{id}` | Entity with properties, sources, relations, mentions (with citations), hidden counts; 404 if missing or forbidden |
| `GET /v1/graph/schema` | Types and relations the caller can see at least one instance of |
| `GET /v1/admin/access` | Admin only: folders, files, rules, readers; no content |
| `POST /v1/admin/access/preview` | Admin only: per-user gains/losses of a new `_acl.yaml`; saves nothing |
| `PUT /v1/admin/access` | Admin only: save a folder's `_acl.yaml`; 409 if its `version` changed; old file backed up |
| `POST /v1/admin/upload` | Admin only: one new file (base64); 201; 409 if the name exists |

Admin routes return 403 for callers outside `admin.group` (audited). There are
no MCP tools for them.

Errors: 401 (missing or unknown user), 403, 404, 409, 422, 500 with only
`"internal error"` (no details). Unexpected `Host` header: 400.

### MCP server (`oc mcp`)

Transports: `stdio`, or `streamable-http` (default `127.0.0.1:8001/mcp`). DNS-rebinding
protection is always on (explicit host and origin allow-lists).

| Tool | Arguments |
|---|---|
| `search` | `caller`, `query` (1–1000), `k` (1–50, default 8) |
| `answer` | `caller`, `question` (1–1000), `k` (1–20, default 6) |
| `get_document` | `caller`, `document_id` |
| `submit_feedback` | `caller`, `chunk_id`, `rating` (`up`/`down`), `comment?`, `query?` |
| `graph_schema` | `caller` |
| `find_entities` | `caller`, `query`, `type?`, `k` (default 10) |
| `get_entity` | `caller`, `entity_id` |

API errors become generic tool errors ("not found", "invalid request",
"unknown demo user", "Open Context API error").

### Gradio UI (`oc ui`, default `127.0.0.1:7860`)
- Demo identity selector with a "Demo identity, not real authentication" banner.
- **Search** tab: up to 20 results (default 5). Each card has a snippet (up to
  600 chars, HTML-escaped), a citation label and URI, modified and ingested
  dates, and a `fresh` or `STALE · N days old` badge. It shows only the
  "🔒 N results hidden by access rules" count, plus 👍/👎 with an optional comment.
- **Answer with LLM** button: an answer card (escaped text, `[n]` markers, cited
  sources, a stale warning, the model name); the passages it was generated from
  are listed below as results. Switching identity clears it.
- **Knowledge graph** tab: a **Show ontology graph** button (also loaded when
  the tab opens) draws the types and relations the current identity can see as
  an SVG diagram — nodes carry entity and property counts, arrows are labelled
  with relation name and `(one)`, hover titles carry descriptions. No external
  script or stylesheet is used.
- The tab has no propose button (removed in D60): the watcher proposes and
  applies new types after each ingest.
- Below the diagram: find entities by name, pick one to see its
  properties, the documents it was built from, its relations (pick a related
  entity to follow it) and the passages that mention it, plus hidden counts.
- **Sources** tab (counts for the current identity) and **Audit** tab (the
  identity's own entries). Both reload when opened.
- **Add data** and **Access** tabs (D57, admin only): upload a file to a
  folder (same rule as the folder, or chosen groups/people), and view or change
  who can read the whole folder or one file, one change at a time: **Check the
  change** lists who will gain or lose which files, then **Yes, save**. Reader
  choices are groups (with members) plus single people in a closed section;
  the admin group is not offered. Non-admins see
  only a view-only message; the overview is fetched per identity and cleared on
  identity change.
- Changing the identity re-runs the search, Sources and Audit as the new user.
- Gradio analytics off unless `GRADIO_ANALYTICS_ENABLED=True`; run history off
  (`/gradio_api/runs` → 404); Gradio's own MCP server off; `show_error=False`.

### CLI (`oc`)

| Command | Options |
|---|---|
| `oc init-db` | Create or migrate the schema |
| `oc ingest` | `--source ID`; rebuilds the graph afterwards if an ontology is configured |
| `oc graph build` | Rebuild the knowledge graph from the index; prints counts and skipped rows |
| `oc ontology draft` | `--out FILE`, `--force`, `--no-profile`, `--ignore-existing`, `--stdout`, `--llm`; write a validated candidate ontology, never applied |
| `oc ontology propose` | `--out FILE`, `--force`, `--max-chunks N`, `--max-chars N`, `--all`; ask local Ollama for new types/relations from new chunks, write a validated candidate, never applied |
| `oc ontology export` | `--out FILE`, `--stdout`, `--from FILE`; write an ontology (by default `graph.ontology`) as OWL/Turtle (no extra dependency) |
| `oc ontology import FILE` | `--out FILE`, `--force`, `--no-profile`, `--ignore-existing`, `--stdout`; merge OWL/Turtle into a candidate draft (needs `--extra trustgraph`) |
| `oc watch` | `--interval S` (default 30), `--once`; re-ingest sources that changed, rebuild the graph, and (with `graph.proposal.enabled`) write an ontology proposal |
| `oc search --as USER QUERY` | `-k` |
| `oc eval` | `--golden`, `-k`, `--json FILE`, `--min-hit-rate X`; exit 1 on any violation or error |
| `oc api` | `--host`, `--port` |
| `oc mcp` | `--transport stdio\|streamable-http`, `--api-url`, `--host`, `--port` |
| `oc ui` | `--api-url`, `--host`, `--port`; reads everything through the API |

Global: `--config FILE`, `-v`.

### Eval harness
`eval/golden.yaml`: 37 cases (21 retrieval including 6 paraphrased, 6
staleness, 10 permission) and 12 canary strings with the users allowed to see
them. Metrics: hit@k, answer@k (expected text in a returned passage), MRR, and
staleness-flag accuracy. Permission violations are counted on every case: a
forbidden document, a canary reaching a user not allowed to see it, or a hit
whose stored ACL does not overlap the user's principals.

## 6. Configuration and environment

`config/open_context.yaml` sections: `embedding`, `chunking`, `freshness`,
`retrieval`, `identity`, `sources` (kinds `folder` and `postgres`). Relative
paths resolve against the YAML file's folder.

| Variable | Used by | Purpose |
|---|---|---|
| `OC_CONFIG` | all | Config file path (default `config/open_context.yaml`) |
| `OC_DATABASE_URL` | core, `seed_sample_db.py` | Store connection; admin URL for seeding |
| `OC_EMBEDDING_PROVIDER` | core | `sentence-transformers` or `fake` |
| `OC_SAMPLE_PG_URL` | ingest | `ops-db` connection (named by `dsn_env`) |
| `OC_SAMPLE_READER_PASSWORD` | `seed_sample_db.py` | Password of the `oc_reader` role (default `oc-reader-dev`) |
| `OC_ALLOWED_HOSTS` | API, UI, MCP | Extra allowed `Host` names, comma-separated, no wildcards |
| `OC_API_URL` | `oc mcp`, `oc ui` | API base URL (default `http://127.0.0.1:8000`) |
| `OC_LLM_PROVIDER`, `OC_LLM_MODEL` | API, CLI, UI | Answers, `oc ontology draft --llm`, `oc ontology propose` and the watcher's proposal: `ollama` (this setup), `none`, or `openai` (`propose` requires local `ollama`) |
| `OC_OLLAMA_URL`, `OC_OPENAI_BASE_URL` | API, CLI | Ollama server URL, OpenAI API URL (unused) |
| `OPENAI_API_KEY` | API, CLI | Only if `OC_LLM_PROVIDER=openai` is set explicitly |
| `OC_TEST_DATABASE_URL` | tests | Server where tests create throwaway databases |
| `OC_RUN_ML` | tests | `1` runs the Docling tests |
| `GRADIO_ANALYTICS_ENABLED` | UI | `True` opts in to Gradio analytics |

`.env.example` holds local demo values for these; no real secrets are committed.

## 7. Data store

PostgreSQL 17 with pgvector (`pgvector/pgvector:pg17`). Migrations live in
`core/store/migrations/`:

- `sources`: id, kind, description, stale_after_days, last_ingested_at.
- `documents`: id, source, uri, title, media type, content hash, modified and
  ingested times, `acl text[]`, metadata.
- `chunks`: text, context, location (jsonb), times, `acl text[]`,
  `embedding vector(384)`, generated `tsv`. Indexes: HNSW (cosine), GIN on
  `tsv`, GIN on `acl`.
- `audit_log` and `feedback`.
- `graph_entities`, `graph_relations`, `graph_mentions` (migration 003), and
  the SQL function `oc_docs_visible` (D48). Row documents' `metadata` now
  also holds the rendered column values the graph is built from.
- `ingest_state` (migration 004): fingerprints of what was last ingested, per
  source, and of the ontology (D50). Hashes only.

The model id and dimension are pinned in the store. Pointing it at a different
model raises `SchemaMismatchError`.

## 8. Running it

The full steps are in the README. In short:

- **uv (verified):** `uv sync --extra ml`, then copy `.env.example` to `.env`,
  then `prepare_sample_data.py`, then `seed_sample_db.py`, then `oc ingest`.
  Then `oc api`, `oc mcp --transport streamable-http` and
  `uv run --env-file .env oc ui`.
  For `oc ontology import`, add the optional exchange dependency:
  `uv sync --extra ml --extra trustgraph`.
- **Docker (not yet verified end to end):** `docker compose up -d --build`,
  then `docker compose run --rm ingest`, and `docker compose run --rm eval`.
  - The compose services are `db`, `setup` (seeds the sample DB and runs
    `init-db`), `api`, `mcp` and `ui`, plus `ingest` and `eval` under the `tools`
    profile.
  - Ports are published on `127.0.0.1` only.
  - The image uses CPU-only PyTorch on Linux, bakes the models in at build
    time, and runs as a non-root user with `HF_HUB_OFFLINE=1`.
  - The first build takes a long time on this machine; dependencies and models
    download slowly.

Sample data:
- **Users:** 4 demo users (`alice`, `bob`, `carol`, `dave`).
- **`company-docs`:** 18 files, including 2 PDFs and 2 DOCX files generated by
  the script.
- **`ops-db`:** tables `catalog.products`, `sales.customers` and `sales.leads`
  (configured with no ACL, so nobody sees it), plus the view
  `sales.contract_summary`. Together they give 17 documents.
- **Excluded column:** `sales.customers.internal_risk_notes` is deliberately
  not configured, so it is never read.

## 9. Security model as implemented

- **Permissions:** ACL filtering inside the ranking SQL, default deny,
  server-side group resolution, and "not found" equal to "forbidden".
- **Provenance:** every hit carries a citation and freshness.
- **Secrets:** they come from the environment only. Postgres connection errors
  are reported without the driver's message. API 500s carry no details.
- **Local only:** compose binds `127.0.0.1`, and the API, UI and MCP check the
  Host header (DNS-rebinding protection).
- **Tests that prove it:**
  - Leak suites (folder and Postgres) with hand-written visibility matrices and
    canary strings.
  - ACL-change re-ingest tests.
  - A recorded-traffic test proving the UI process never *receives* hidden
    content from the API.
  - Graph leak suite (D48).
  - Eval violation checks.
- **Mutation checks:** I ran them by hand during development, removing ACL
  filters or widening ACLs, and the suites failed (see D17 and the slice 7
  commit message). They are not automated. The one automated mutation is
  `tests/eval/test_eval.py::test_eval_catches_an_acl_bug`.

**Known exposures, by design in Phase 1:**
1. The identity is a demo identity: anyone who can reach the services can act
   as any user. Mitigation: local-only binding.
2. The hidden count reveals that matching restricted content exists (it can be
   turned off).
3. Source names and kinds are visible to every user.

## 10. Phase 1 acceptance criteria

| # | Criterion | Status | Evidence |
|---|---|---|---|
| 1 | `docker compose up` + one ingest command makes the sample data queryable via UI and MCP | **Not yet verified** | The equivalent uv path was verified live (UI search and identity switch, MCP `search` per user). The Docker end-to-end run is pending (D42). |
| 2 | Zero leaks in the permission suite, including after an ACL change and re-ingest; the UI never receives hidden content | Met | `tests/permissions/` (folder and Postgres matrices, canaries, ACL-change and table-removal re-ingest), `tests/ui/test_ui.py::test_ui_never_receives_hidden_content`, eval: 0 violations |
| 3 | Every result has source, freshness and citation in the API, MCP and UI | Met | `SearchHit` requires `citation` and `freshness`; `test_every_hit_has_source_freshness_and_citation` (API), `test_search_returns_citations_and_freshness` (MCP), `test_stale_badge_and_citation_rendered` (UI) |
| 4 | Switching the demo identity in the UI changes results for the same query | Met | `tests/ui/test_ui.py::test_switching_identity_changes_results`; checked live (Alice: 2 hidden; Bob: *Salary Bands 2026* first) |
| 5 | Eval runs with one command and prints a table | Met | `oc eval`; `tests/eval/test_eval.py::test_oc_eval_prints_a_table_and_sets_the_exit_code`; `docs/reports/eval_results.md` |
| 6 | Tests, lint and type-check pass | Met locally | 495 passed, 3 skipped; ruff and mypy clean. CI has never run (no remote). |

## 11. Known limitations and gaps

- **LLM answers:** run live against local Ollama `qwen2.5:7b`; answer quality is
  not evaluated, and prompt injection from permitted documents is mitigated, not
  prevented (D44). External APIs are not used.
- **Not built:** real
  authentication, row-level ACLs for Postgres, change data capture, and any
  use of feedback in ranking.
- **Admin tabs (D57):** only folder sources; Postgres table ACLs and users and
  groups (`users.yaml`) are still edited by hand. Files cannot be deleted or
  renamed from the UI. "Use the parent folder's rule" exists in the API
  (`inherit`) but not in the UI. A change reaches search only after the next
  ingest (about a minute with `oc watch`), so removing access is not instant.
  The admin is a demo identity like every other user: anyone who can reach the
  API can name it, which is why everything stays on `127.0.0.1`.
- **No relevance cutoff.** Search always returns up to k permitted passages,
  so when the real answer is hidden or missing, weak matches fill the list.
  Example: for Alice, "salary band for a Staff Engineer" returns the onboarding
  checklist first.
- **Ranking:** MRR 0.948 on the golden set. Two cases place the right
  document 3rd and 4th (`atlas-rollback`, `robot-upload-interval`). With 35
  sample documents, hit@5 is saturated and says little.
- **Knowledge graph:** only Postgres tables can be mapped; mentions are exact
  label/alias matches; no inference; not covered by the eval; rebuilt in full.
  The ontology itself is still authored and approved by a person:
  `oc ontology draft` proposes one from the table schema (D51), with an optional
  local-LLM naming/description review (D52), but it is written to a candidate
  file that nothing loads automatically.
  `oc ontology export`/`import` (D53) exchange that vocabulary as OWL/Turtle with
  TrustGraph or Protégé; the exchange is one-way and manual, OWL cannot carry
  keys, label templates or row mappings, and the graph/ACL path is unchanged.
  `oc ontology propose` (D54) grows the vocabulary from new **documents** with
  local Ollama; it writes another candidate. The watcher applies its additions
  to `ontology.yaml` when `graph.proposal.auto_apply` is on (D60). A proposed
  type has no table mapping, so it creates no entities or mentions until a
  source table maps to it — it is vocabulary for review, not new graph data.
  Chunk text is sent to the model, so only a loopback Ollama URL is accepted;
  the state table records content hashes so later runs read only new text.
  The Gradio **Knowledge graph** tab draws the same vocabulary the caller may
  see (D55) and runs that proposal from a button in the `oc ui` process; types
  without a visible entity are absent from the diagram, and the button needs
  the UI process to have the store and LLM environment.
  Testing steps (unit, live round trip, rename, permissions) and a walkthrough
  for new tables are in [ontology-exchange.md](../guides/ontology-exchange.md).
  Databases ingested before this change need `oc ingest` again (the graph
  build reports rows without stored values).
- **Re-ingest reads the whole source:** each run (manual or by `oc watch`) lists
  every file or row and hashes it, but parses and embeds only new or changed
  documents (D58). The first run after upgrading rewrites everything once
  (stored documents carry no chunking setting yet). A large new PDF still takes
  minutes on a CPU, and files added during that run wait for the next one.
- **Full-text search** uses the `english` configuration only. OCR is disabled,
  so scanned PDFs yield no text.
- **Demo-only data:** the identity directory is a YAML file and there is no
  user management. The audit API returns at most the last 200 entries per call.
- **Testing:** only on the sample data, on one machine (Windows 10, Docker
  Desktop); not scale-tested.
- **Docker** is not verified end to end yet, and the CI workflow has never run.

## 12. Operating notes

- **Adding files:** as the `admin` identity use the **Add data** tab, or copy
  the file into a folder source by hand. Either way the watcher ingests it.
- **Changing access:** for folders, use the **Access** tab as `admin` (it shows
  who gains or loses access before saving and backs up the old file to
  `config/acl_backups/`), or edit `_acl.yaml` by hand. For Postgres tables, edit
  `acl` in the config. With
  `oc watch` running (the launcher starts it) the source is re-ingested within
  about a minute; otherwise run `oc ingest`. A new ACL takes effect only after
  re-ingest.
- **Adding a source:** add it under `sources:` in the config. For Postgres,
  create a SELECT-only role and put its URL in the environment variable named by
  `dsn_env`.
- **Changing the embedding model:** this needs a fresh store; the old one
  raises `SchemaMismatchError`.
- **Resetting Docker data:** `docker compose down -v` deletes the database
  volume.
- **Sample staleness** is relative to "now". Re-running
  `prepare_sample_data.py` (or `--times-only`) and `seed_sample_db.py` resets
  the dates.

## 13. Suggested next steps

These are suggestions only; none of them is implemented.

1. Verify the Docker path end to end, push to a remote, and get CI green.
2. Replace the demo identity with real authentication (OIDC for API and UI, MCP authorization).
3. Add a relevance threshold or "no good match" state, and extend the golden set with harder, larger data.
4. Make ingestion cheaper still: per-file fingerprints so a run does not hash every file, and change data capture for Postgres (unchanged documents are already skipped, D58).
5. Add answer-quality cases (faithfulness, citation correctness) to the eval, using the local Ollama model.
6. Extend the admin tabs: delete or rename files, manage Postgres table ACLs, and edit groups, all with the same check-then-save flow and audit.
