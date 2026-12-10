# Open Context

A self-hostable, permission-aware context layer for AI agents. Open Context
ingests company data (documents and databases), keeps every passage tied to its
source, freshness and access-control list, and serves it to agents through
**MCP** and an **HTTP API**, and to people through a **Gradio UI**. The same
question returns different results for different users, and nothing a user may
not see ever leaves the server.

## Documentation

| Read this | For |
|---|---|
| **[docs/USER_GUIDE.md](docs/USER_GUIDE.md)** | Starting it, using the UI, adding documents and tables, permissions, the ontology tools, MCP, the API, troubleshooting |
| **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)** | How it works: layers, data flows (ingest, search, answers, graph, watcher, ontology tools), the permission model, the data model |
| [docs/HANDOVER.md](docs/HANDOVER.md) | Project status, what is built and verified, limits, next steps |
| [docs/decisions.md](docs/decisions.md) | Every design decision with its reason (D1–D56) |
| [docs/sample_data.md](docs/sample_data.md) | The demo company, its users, documents and tables |
| [docs/ontology-exchange.md](docs/ontology-exchange.md) | Testing the OWL export/import and adding new tables to the graph |
| [docs/eval_results.md](docs/eval_results.md) | Latest evaluation run |
| [docs/research_answers.md](docs/research_answers.md) | Research questions, open-source tools used, proposed next designs |

## What is built

| Area | Status |
|---|---|
| Ingestion of folders (Markdown, text, HTML, PDF, DOCX, XLSX) and PostgreSQL tables/views | Built |
| Permissions: per-document and per-table ACLs, filtered inside SQL, default deny | Built, leak-tested |
| Hybrid search (vectors + full text) with citations and freshness (STALE badges) | Built |
| Cited answers from a local LLM (Ollama), from permitted passages only | Built |
| Access for agents (MCP), programs (HTTP API) and people (web UI) | Built |
| Audit log and feedback | Built |
| Ontology and knowledge graph (entities, relations, mentions) with the all-sources access rule | Built |
| Automatic re-ingest when files, rows or config change (`oc watch`) | Built |
| Add files and set who may read them from the web UI (admin only), with a check of who gains or loses access before saving | Built |
| Ontology suggestions: from the schema, from new documents (local LLM), OWL exchange with TrustGraph/Protégé | Built; suggestions are never applied automatically |
| Golden evaluation with permission-violation checks | Built: 0 violations |
| One-click Windows launcher | Built |
| Docker Compose path | Written, not yet verified end to end |
| Skipping unchanged documents on re-ingest (only new or changed files are parsed) | Built |
| Real authentication, row-level database ACLs | Not built (next steps) |

> **Demo identity, not authentication.** Callers say who they are (`X-OC-User`
> header, the MCP `caller` argument, the UI's identity selector). That is enough
> to demonstrate permission-aware retrieval, but anyone who can reach the
> services can act as anyone. Everything is bound to `127.0.0.1` for this reason.
> Real authentication is planned for a later phase.

---

## Quickstart (Docker, ~10 minutes)

> Status: the Docker path is written but not yet verified end to end (see
> decision D42). The uv path below is verified.

Needs Docker with Compose v2 and about 6 GB of free disk. The first build
downloads CPU-only PyTorch, Docling and the embedding models, which takes
5-10 minutes; later starts take seconds.

```bash
docker compose up -d --build      # db, setup, api, mcp, ui
docker compose run --rm ingest    # ingest the sample documents and database
```

`ingest` should print two lines with `errors=0`:

```
company-docs: seen=22 written=22 chunks=62 removed=0 errors=0
ops-db: seen=17 written=17 chunks=17 removed=0 errors=0
```

Then:

| What | Where |
|---|---|
| UI | http://localhost:7860 |
| API (OpenAPI docs) | http://localhost:8000/docs |
| MCP (streamable HTTP) | http://localhost:8001/mcp |
| Eval table | `docker compose run --rm eval` |

Stop with `docker compose down` (add `-v` to delete the database volume).

### What the sample data contains

A fictional company, Halcyon Robotics, with four demo users (full description:
[docs/sample_data.md](docs/sample_data.md)):

| User | Groups | Sees, for example |
|---|---|---|
| `alice` | engineering, all-staff | runbooks, architecture, the postmortem |
| `bob` | hr, all-staff | salary bands, HR investigations, review process |
| `carol` | finance, executives, all-staff | budget, Q3 financials, Project Falcon, contracts |
| `dave` | contractors | public docs, the onboarding checklist, the product catalog |

Two sources:
- **company-docs**: `sample_data/docs` (Markdown, text, PDF, DOCX, XLSX). Access comes
  from `_acl.yaml` files in each folder.
- **ops-db**: a PostgreSQL database (products, customers, contracts and leads),
  read through a read-only role. Access is set per table in
  `config/open_context.yaml`.

Some documents are deliberately old, to show stale badges. One folder and one
table have no access rules at all, so nobody can see them.

### A two-minute tour of the UI

1. Open http://localhost:7860. The identity selector at the top says
   **Demo identity**; it starts as Alice.
2. Search for `salary band for a Staff Engineer`. Alice gets no salary data, and
   the page shows **🔒 N results hidden by access rules**: a count only, never titles or text.
3. Switch the identity to **Bob Okafor** (HR). The same search runs again as Bob and now
   returns *Salary Bands 2026* with its citation and dates.
4. Search for `hotel limit per night`. The travel policy result has an orange
   **STALE · N days old** badge: it is older than the source's freshness threshold.
5. Rate any result with 👍 or 👎 and add a comment.
6. Open **Sources**: the document counts include only what the current identity
   may read. Open **Audit**: the identity's own calls, with the channel (`ui`, `mcp`,
   `api`), the query, how many results were returned and how many were hidden.

### Connect an agent over MCP

The server exposes `search`, `answer`, `get_document`, `submit_feedback`, and
the knowledge-graph tools `graph_schema`, `find_entities` and `get_entity`.
Each takes `caller`, the demo user to act as. Results carry `citation`
(source, document, page or heading, table row) and `freshness`
(modified, ingested, `is_stale`).

Claude Code:

```bash
claude mcp add --transport http open-context http://localhost:8001/mcp
```

Any MCP client that supports streamable HTTP can use `http://localhost:8001/mcp`.
For clients that only launch stdio servers, run the MCP server locally against
the API (needs the uv setup below):

```json
{
  "mcpServers": {
    "open-context": {
      "command": "uv",
      "args": ["--directory", "/path/to/open-context", "run", "oc", "mcp",
               "--transport", "stdio", "--api-url", "http://localhost:8000"]
    }
  }
}
```

Then ask, for example: *"As carol, when does the Polder Foods contract end? Cite the source."*

### Knowledge graph (ontology)

`config/ontology.yaml` defines entity types (Product, Customer, Person,
Contract) with typed properties, the relations between them, and how rows of
the `ops-db` tables become entities. `oc ingest` builds the graph after
ingesting; `oc graph build` rebuilds it alone and lists rows it skipped (for
example a value outside an enum).

`oc ontology draft` proposes that file from the source schema: it reads the
PostgreSQL catalog for the configured tables (keys, foreign keys, enum types,
column names and, with value sampling, low-cardinality values), reuses the
current names and relations as a prior, validates the result with the normal
loader, and prints a diff. It writes `config/ontology.draft.yaml` and **never
applies it**; review the YAML, then merge it or point `graph.ontology` at it.

Add `--llm` to let the configured model (local Ollama by default) rename the
existing types, properties and relations and write one-sentence descriptions.
It receives schema names only, cannot add or remove anything, and every
suggestion is checked or dropped. Without the flag no model is called.

```bash
uv run --env-file .env oc ontology draft                  # candidate next to ontology.yaml
uv run --env-file .env oc ontology draft --llm            # + local Ollama naming/descriptions
uv run --env-file .env oc ontology draft --ignore-existing --stdout   # schema only, to the terminal
```

`oc ontology propose` covers the other direction: new documents. It sends only
chunks that were not proposed on before (tracked by content hash) to the local
Ollama model, which suggests new types and relations. The result is validated,
diffed and written to `config/ontology.proposed.yaml`; the command itself never applies it.
Document text is sent, so only a local Ollama server is accepted. Proposed types
have no table mapping yet, so they add vocabulary but build no graph entities
until a source table maps to them.

```bash
uv run --env-file .env oc ontology propose            # candidate from new chunks
uv run --env-file .env oc ontology propose --all      # re-read every chunk
```

With `graph.proposal.enabled: true`, `oc watch` runs the same step automatically
after a re-ingest. With `graph.proposal.auto_apply: true` (on in the sample
config) it also **adds** the new types and relations to `config/ontology.yaml`:
add-only, validated, comments kept, the previous file copied to
`config/ontology_backups/`; the graph is rebuilt on the next poll and the API
reloads the file (D60).

The Gradio UI's **Knowledge graph** tab draws the ontology you may see (types as
nodes, relations as arrows with their names and cardinality).

#### Edit the ontology in TrustGraph (optional, one-way for now)

`oc ontology export` writes the configured ontology as OWL/Turtle for the
[TrustGraph](https://trustgraph.ai) Workbench, and `oc ontology import` merges an
edited Turtle file back into a **candidate draft**:

```bash
uv run --env-file .env oc ontology export              # config/ontology.owl (generated)
uv run --env-file .env oc ontology import edited.ttl   # -> ontology.draft.yaml, never applied
```

Export needs nothing extra; import needs `uv sync --extra trustgraph` (rdflib).
Mappings, keys, label templates, aliases and mention types have no OWL
equivalent, so they travel as `oc:` annotations and the database draft still
decides which rows become entities. A class with no matching table, or a
relation with no mapping, is reported in the notes and ignored — it could not
build entities. TrustGraph itself is not part of the stack: the OWL file is
imported by hand, and nothing at request time depends on it. See
`deploy/trustgraph/README.md`. [Protégé](https://protege.stanford.edu) opens the
same file offline for a visual class/property view.

To test the loop — unit tests, a round trip with no edits, a real rename, and
the permission check — and to run it on your own tables, see
**[docs/ontology-exchange.md](docs/ontology-exchange.md)**. The short version:

```bash
uv run pytest tests/unit/test_ontology_owl.py -q
uv run --env-file .env oc ontology export
uv run --env-file .env oc ontology import config/ontology.owl --force   # -> "no changes proposed"

# a candidate from new tables, exported before it is applied
uv run --env-file .env oc ontology export --from config/ontology.next.yaml \
  --out config/ontology.next.owl
```

Access follows the documents: an entity or relation is shown only if the caller
may read **every** document it was built from, and a mention only if the caller
may read that passage. Dave sees products but no customers; Alice sees
customers but no contracts; Carol sees everything. Every entity lists its
source documents with freshness, and every mention has a citation.

In the UI, open **Knowledge graph** to see the ontology diagram (only the types
you may read), then search for `Polder` and pick the entity.
Over the API:

```bash
curl -s http://localhost:8000/v1/entities/search -H "X-OC-User: carol"   -H "Content-Type: application/json" -d '{"query": "Polder"}'
curl -s http://localhost:8000/v1/entities/Customer:3 -H "X-OC-User: carol"
```

### LLM answers (local, optional)

"Answer with LLM" in the UI, `POST /v1/answer` and the MCP `answer` tool write
a short answer with `[n]` citations, using a local [Ollama](https://ollama.com)
model and **only the passages the caller may read**. Nothing leaves the machine.

```bash
ollama pull qwen2.5:7b          # once; any chat model works (OC_LLM_MODEL)
```

An answer that cites no passage is withheld, and every answer returns the
numbered passages it was generated from, with citations and freshness. Without
Ollama running, answers return 503 and everything else works. Turn it off with
`llm.provider: none` in the config.

This setup is **local only**: no external API is used. The OpenAI provider still
exists in the code for a later phase, but it is not configured here and no
passages are sent to OpenAI. If you ever switch `OC_LLM_PROVIDER=openai`, the
permitted passages would leave the machine and `OPENAI_API_KEY` would be
required.

### Call the API

```bash
curl -s http://localhost:8000/v1/search \
  -H "X-OC-User: dave" -H "Content-Type: application/json" \
  -d '{"query": "Is the Kestrel K1 still sold?", "k": 3}'
```

(In Windows PowerShell use `curl.exe` and escape the inner quotes, or use
`Invoke-RestMethod`.) Endpoints: `POST /v1/search`, `GET /v1/documents/{id}`,
`POST /v1/feedback`, `GET /v1/sources`, `GET /v1/audit`, `GET /v1/demo-users`,
`POST /v1/answer`, `POST /v1/entities/search`, `GET /v1/entities/{id}`,
`GET /v1/graph/schema`, `GET /health`. Without a valid `X-OC-User` the API answers 401. For a document
the caller may not read it answers 404, exactly as if it did not exist.

---

## Without Docker (uv)

Needs Python 3.12, [uv](https://docs.astral.sh/uv/) and a PostgreSQL 17 server
with pgvector. The easiest database is the compose one: `docker compose up -d db`
(on `127.0.0.1:5433`).

```bash
uv sync --extra ml                                   # app + Docling + sentence-transformers
cp .env.example .env                                 # DB URLs (edit if your DB differs)
uv run python scripts/prepare_sample_data.py         # generate sample PDF/DOCX, set file dates
uv run --env-file .env python scripts/seed_sample_db.py   # sample ops DB + read-only role
uv run --env-file .env oc ingest                     # first run downloads the models
uv run --env-file .env oc ontology draft             # optional: propose an ontology from the DB
```

Run the services, each in its own terminal:

```bash
uv run --env-file .env oc api                                  # http://127.0.0.1:8000
uv run oc mcp --transport streamable-http                      # http://127.0.0.1:8001/mcp
uv run --env-file .env oc ui                                   # http://127.0.0.1:7860
uv run --env-file .env oc watch                                # re-ingest on changes
```

### Keeping the index up to date (`oc watch`)

`oc watch` checks every source every 30 seconds (`--interval`) and re-ingests a
source when something in it changed: a new, edited, renamed or deleted file, an
edited `_acl.yaml`, a new or changed row in a configured table, or a change to
that source in `config/open_context.yaml`. The knowledge graph is rebuilt after
each re-ingest, and also when `config/ontology.yaml` changes.

- A change is ingested once it has been the same for two checks, so a file that
  is still being copied is not read half-written (up to about a minute).
- It uses the same code as `oc ingest`, so the same rules hold: a file no
  `_acl.yaml` covers is visible to nobody, and a broken `_acl.yaml` aborts the
  run without changing anything. A broken source is retried only after it
  changes again.
- `oc watch --once` checks once, ingests what changed and exits.
- With `graph.proposal.enabled: true`, a re-ingest also writes an ontology
  candidate from the new text (see **Knowledge graph** above); it is never
  applied.
- The logs name sources and counts only, never content.

Limits: a changed source is re-ingested in full (every file is parsed and
embedded again), and checking a database source reads its configured tables on
every check. The API reads the ontology at start-up, so after editing entity
types restart it to see the new type descriptions in `/v1/graph/schema`.

### One-click launcher (Windows)

`OpenContext.exe` does all of the above with one double-click.

- It starts Docker Desktop and the `db` container if they are not running.
- On an empty store it prepares the sample data and ingests it. On later runs it only checks the schema.
- It starts the API, the MCP server, the UI and `oc watch`, and opens the UI in the browser. New or changed files and rows are ingested automatically while it runs.
- To stop, press Enter or close the window: the services stop with it. The database container keeps running.
- Each service writes its output to `logs/api.log`, `logs/mcp.log`, `logs/ui.log` and `logs/watch.log`.

It needs `uv` on `PATH`, Docker Desktop and a `.env` file. Keep the exe in the
project folder, or in any folder below it. Build it with:

```bash
uvx pyinstaller --onefile --console --name OpenContext --distpath . scripts/launcher.py
```

The exe is not committed (`.gitignore`). The source is `scripts/launcher.py`,
which uses only the standard library. Antivirus tools sometimes flag
PyInstaller executables. If that happens, run `uv run python scripts/launcher.py`
instead.

Useful commands:

```bash
uv run --env-file .env oc search --as alice "deployment rollback"   # quick CLI search
uv run --env-file .env oc eval                                       # golden eval table
uv run --env-file .env oc eval --json eval.json --min-hit-rate 0.9  # CI-style gate
```

`uv sync` without `--extra ml` installs a light setup (no models). It is enough
for the tests, lint and type-check, which use a deterministic fake embedder.

---

## Configuration

Everything is in [`config/open_context.yaml`](config/open_context.yaml) (path
override: `OC_CONFIG`). Secrets come only from the environment:

| Variable | Purpose |
|---|---|
| `OC_DATABASE_URL` | Open Context's own store (PostgreSQL + pgvector) |
| `OC_SAMPLE_PG_URL` | Connection string for the `ops-db` source (named by `dsn_env` in the config) |
| `OC_EMBEDDING_PROVIDER` | `sentence-transformers` (default) or `fake` (tests/offline) |
| `OC_ALLOWED_HOSTS` | Extra `Host` header names the services accept (default: localhost only) |
| `OC_API_URL` | API base URL for `oc mcp` and `oc ui` |
| `OC_LLM_PROVIDER` / `OC_LLM_MODEL` | Answers, `oc ontology draft --llm` and `oc ontology propose`: `ollama` (this setup), `none`, or `openai` (`propose` requires local `ollama`) |
| `OC_OLLAMA_URL` / `OC_OPENAI_BASE_URL` | Ollama server URL / OpenAI API URL (unused) |
| `OPENAI_API_KEY` | Only if you explicitly switch to `OC_LLM_PROVIDER=openai` |

**Folder source.** Access comes from `_acl.yaml` files. The nearest file up the
folder tree wins, and `files:` entries override `default:` for files in that
folder. A file that no manifest covers is visible to nobody.

```yaml
# sample_data/docs/engineering/_acl.yaml
default: [group:engineering]
files:
  incident_postmortem_2026_09.md: [group:engineering, group:executives]
```

**PostgreSQL source.** It is read-only: one read-only transaction per snapshot,
plus a SELECT-only role of your own. Only the listed columns are read. Each row
becomes a document cited as `table <schema.table>, row <key>`, and each table
also gets a schema document. Views work too: use one to join in names, like the
sample's `sales.contract_summary`.

```yaml
- id: ops-db
  kind: postgres
  dsn_env: OC_SAMPLE_PG_URL
  stale_after_days: 365
  tables:
    - name: sales.customers
      key: [id]
      columns: [name, industry, region, tier, account_manager, notes, updated_at]
      title: "Customer: {name}"
      modified_column: updated_at
      acl: [group:all-staff]          # omit = visible to nobody
```

After changing ACLs or data, run `oc ingest` again. Each run is a full snapshot:
documents are replaced with their new ACLs, and removed ones disappear. If a
source fails, the run stops and the previous data stays as it was.

---

## Security model

- **Permission filtering happens inside the SQL that ranks results**, for both
  the vector and the keyword search. Content the caller may not see never
  reaches application code, the API response, MCP or the UI. A recorded-traffic
  test checks the UI side.
- **Default deny** everywhere: a missing or empty ACL means nobody.
- **Every result has provenance**: source, URI, citation label, the source
  modified time, the ingested time and the stale flag.
- **Knowledge graph items are visible only if every source document is**
  (filtered in SQL; a deleted document hides what it produced).
- **Every call that reaches the core service is audited**, including denials
  and errors. If the audit write fails, the call fails. Requests the API rejects
  before the service (missing identity header, invalid body) and the
  `oc search` / `oc ingest` CLI commands are not audited.
- **Local only**: Docker ports are published on `127.0.0.1`, and the API, MCP
  server and UI reject unexpected `Host` headers (DNS-rebinding protection).

Known limits in Phase 1:
- The identity is a demo identity, not authentication.
- The "N results hidden" count tells a user that matching restricted content
  exists. Turn it off with `retrieval.report_hidden_count: false`.
- Source names and kinds are visible to every user.
- PostgreSQL ACLs are per table, not per row (use views to split audiences).
- LLM answers only see the caller's permitted passages, but a permitted document
  can still try to mislead the model (prompt injection); check the citations.

---

## Development

```bash
uv sync                                      # dev tools included by default
docker compose up -d db                      # test database on 127.0.0.1:5433
uv run --env-file .env pytest                # OC_TEST_DATABASE_URL from .env
uv run ruff check . && uv run ruff format --check .
uv run mypy
```

Integration tests create and drop their own databases, and the leak suites use
canary strings. `OC_RUN_ML=1` also runs the Docling tests. A CI workflow
(`.github/workflows/ci.yml`) is written but has never run: no git remote is set up. The OWL export/import loop is
unit-tested; the live round trip, the rename test and the new-data walkthrough
are in [docs/ontology-exchange.md](docs/ontology-exchange.md).

```
src/open_context/
  core/            models, interfaces, config, connectors, parsers, ingest, store,
                   retrieval, policy, identity, audit, feedback, service (the one core)
  api/             FastAPI app (thin layer over ContextService)
  mcp_server/      MCP server (thin client of the API)
  ui/              Gradio UI (thin client of the API)
  eval/            golden-set eval (oc eval)
  net.py           Host-header allow-lists
config/            open_context.yaml, ontology.yaml (ontology.draft.yaml and
                   ontology.proposed.yaml are ignored)
sample_data/       demo users, documents with _acl.yaml, ops database seed
eval/golden.yaml   37 golden questions (retrieval, staleness, permission)
scripts/           sample data, sample DB seed, model warm-up
docs/              user guide, architecture, handover, decisions, sample data,
                   ontology exchange, eval results, research answers, presentations
```
