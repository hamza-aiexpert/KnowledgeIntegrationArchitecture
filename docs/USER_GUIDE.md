# Open Context: user guide

How to start Open Context, use it, add your own data, and look after it. For how
it works inside, read [ARCHITECTURE.md](ARCHITECTURE.md).

The examples use Windows PowerShell, because this project runs on Windows. The
same `uv run ...` commands work in any shell.

Contents:

1. [What you need](#1-what-you-need)
2. [Start it](#2-start-it)
3. [Use the web UI](#3-use-the-web-ui)
4. [Add your own documents](#4-add-your-own-documents)
5. [Control who sees what](#5-control-who-sees-what)
6. [Add database data](#6-add-database-data)
7. [Work with the knowledge graph and the ontology](#7-work-with-the-knowledge-graph-and-the-ontology)
8. [Connect an AI agent (MCP)](#8-connect-an-ai-agent-mcp)
9. [Call the HTTP API](#9-call-the-http-api)
10. [Run it day to day](#10-run-it-day-to-day)
11. [Troubleshooting](#11-troubleshooting)
12. [Command reference](#12-command-reference)

---

## 1. What you need

| Requirement | Why | How to check |
|---|---|---|
| Windows 10/11 with Docker Desktop | Runs the PostgreSQL database | Docker Desktop opens |
| [uv](https://docs.astral.sh/uv/) on `PATH` | Runs the Python app | `uv --version` |
| A `.env` file in the project folder | Database URLs and settings | Copy `.env.example` to `.env` |
| [Ollama](https://ollama.com) with a model (optional) | LLM answers and ontology suggestions | `ollama list` shows `qwen2.5:7b` |
| About 6 GB free disk | Models and the database | — |

Install the model once (only needed for **Answer with LLM** and the ontology
suggestion tools; search works without it):

```powershell
ollama pull qwen2.5:7b
```

The first start downloads the embedding and parsing models, which takes a few
minutes. Later starts are fast.

---

## 2. Start it

### Option A: one click (recommended on Windows)

Double-click **`OpenContext.exe`** in the project folder. It:

1. starts Docker Desktop and the database if they are not running;
2. on the very first run, creates the sample data and ingests it;
3. starts the API, the MCP server, the web UI and the **watcher** (which picks
   up new or changed files and rows by itself);
4. opens the UI in your browser.

The window shows where everything runs:

```
UI   http://127.0.0.1:7860
API  http://127.0.0.1:8000/docs
MCP  http://127.0.0.1:8001/mcp
```

To stop, press **Enter** in that window or close it. The database container
keeps running; that is fine.

If an antivirus tool blocks the exe, run the same launcher with:

```powershell
uv run python scripts/launcher.py
```

### Option B: by hand with uv

Once, to set up:

```powershell
uv sync --extra ml
Copy-Item .env.example .env
docker compose up -d db
uv run python scripts/prepare_sample_data.py
uv run --env-file .env python scripts/seed_sample_db.py
uv run --env-file .env oc ingest
```

Then each service in its own terminal:

```powershell
uv run --env-file .env oc api
```

```powershell
uv run oc mcp --transport streamable-http
```

```powershell
uv run --env-file .env oc ui
```

```powershell
uv run --env-file .env oc watch
```

### Option C: Docker Compose

`docker compose up -d --build`, then `docker compose run --rm ingest`. This path
is written but not yet verified end to end, so prefer A or B.

---

## 3. Use the web UI

Open http://127.0.0.1:7860.

### Pick who you are

The **Demo identity** selector at the top decides whose permissions apply. The
sample company has four people, plus an admin:

| User | Groups | Can see, for example |
|---|---|---|
| Alice | engineering, all-staff | runbooks, architecture, the postmortem, customers |
| Bob | hr, all-staff | salary bands, HR investigations, benefits |
| Carol | finance, executives, all-staff | budgets, financials, contracts, everything above |
| Dave | contractors | public docs, the onboarding checklist, the product catalog |
| Admin (Data Steward) | admins | no documents; can add files and change access (tabs below) |

This is a demo identity, not a login: it exists to show permissions working.
See [sample_data.md](sample_data.md) for the full list.

### Search tab

1. Type a question, for example `salary band for a Staff Engineer`, and press
   **Search**.
2. Each result card shows the passage, where it came from (document, page or
   heading, table row), when it was modified and ingested, and a **fresh** or
   **STALE** badge.
3. If matching content exists that you may not read, you see only
   **🔒 N results hidden by access rules**: a number, never a title or text.
   Switch to Bob and the same search shows the salary bands.
4. **Answer with LLM** writes a short answer with `[1]`, `[2]` markers that
   point to the listed passages. It uses only passages the current identity may
   read. If no passage supports an answer, it says so instead of guessing.
5. 👍 / 👎 with an optional comment records feedback on a passage.

### Knowledge graph tab

- **Show ontology graph** draws the entity types and relations you can see
  (types you have no access to are not drawn). Hover a box for its properties.
- **Find an entity**: type `Polder`, `Kestrel` or `C-2026`, press **Find**, then
  pick an entity from the list. You see its properties, the documents it was
  built from (with freshness), its relations (pick a related entity to follow
  it) and the passages that mention it.
- **Propose ontology from new data** asks the local model for new types and
  relations in recently added text. It writes a suggestion file and changes
  nothing (see section 7.3). It can take a few minutes on a CPU.

Try it as different users: Carol sees contracts, Alice sees customers but no
contracts, Dave sees only products.

### Sources and Audit tabs

- **Sources**: each source and how many documents the current identity may read
  in it. Use it to check that a newly added file arrived.
- **Audit**: the current identity's own recent calls (from the UI, MCP or API),
  with how many results were returned and how many were hidden.

### Add data and Access tabs (admin only)

These two tabs let you add documents and decide who may read them without
editing any file by hand. Pick **Admin (Data Steward)** as the identity; anyone
else sees only a "view-only" message. The admin reads no documents: these tabs
show file names and rules, never content.

**Add data** (three steps):

1. **Folder**: pick where the file goes, for example `company-docs / facilities`.
   Under it you see who can already read files there. To make a new folder,
   type its name in **New subfolder inside it**.
2. **File**: drop or choose one file (`.md`, `.txt`, `.html`, `.pdf`, `.docx`,
   `.xlsx`; at most 20 MB). A file with the same name is never replaced: rename
   yours instead.
3. **Who may read it**: keep **Same as the folder**, or pick **Choose groups and
   people** and tick them. Each group shows its members, so you can see who you
   are choosing.

Press **Add file**. The message says where the file went and who can read it.
It becomes searchable within about a minute (the watcher picks it up), or after
`oc ingest`.

**Access**:

1. Pick a folder. The table lists every file, who can read it, where that rule
   comes from (its own rule, this folder, or a parent folder) and which demo
   users that means.
2. Change the rule: tick who may read the files in this folder, or tick **Use the
   parent folder's rule**. For one file that needs a different rule, pick it
   under **Optional: a different rule for one file**, tick its readers and press
   **Give this file its own rule** (or **Use the folder rule for this file** to
   remove its exception).
3. Press **1. Preview changes**. Nothing is saved yet. You see, per person, which
   files they would gain or lose, and the exact `_acl.yaml` that will be written.
4. If that is what you want, press **2. Save**. Save is only enabled right after
   a preview of exactly these settings; change anything and you must preview
   again.

Every save keeps a copy of the old `_acl.yaml` in `config\acl_backups\` and is
recorded in the Audit tab. If someone else changed the same folder's rules after
you opened it, the save is refused: reopen the folder and try again. New rules
apply to search after the next ingest (about a minute with the watcher).

---

## 4. Add your own documents

The easiest way is the **Add data** tab (section 3, admin only). To do it by hand:

1. Put the file in a folder of a configured folder source. In the sample setup
   that is `sample_data\docs` and its subfolders.
2. Make sure an `_acl.yaml` covers it (section 5). **A file that no `_acl.yaml`
   covers is visible to nobody.**
3. Wait about a minute. The watcher checks every 30 seconds and ingests a change
   once it has been stable for two checks (so a file that is still copying is not
   read half-written). The knowledge graph is rebuilt afterwards.
4. Check it: open **Sources** in the UI (the count goes up) or search for a phrase
   from the file.

Without the watcher running, ingest by hand:

```powershell
uv run --env-file .env oc ingest
```

**Supported formats:** `.md`, `.markdown`, `.txt`, `.html`, `.htm`, `.pdf`,
`.docx`, `.xlsx` (each sheet becomes a table). Not supported: `.xls`, `.csv`,
scanned PDFs without a text layer (OCR is off), images.

Editing or deleting a file works the same way: the watcher re-ingests the
folder, and a deleted file disappears from search.

**What happens to documents in the graph?** A document becomes searchable and
answerable right away. It does not create new graph entities (those come from
database tables, section 6), but if it names a known entity (for example a
product name), it appears under that entity's **Mentioned in**.

### Add a new document folder

Add a source to `config/open_context.yaml`:

```yaml
sources:
  - id: legal-docs                 # a short, unique name
    kind: folder
    path: D:/Company/Legal         # absolute, or relative to the config file
    stale_after_days: 365          # older files get a STALE badge
```

Then put an `_acl.yaml` at the top of that folder. The watcher reloads the
config on every check, so it ingests the new source within about a minute; it
then appears in the **Sources** tab.

---

## 5. Control who sees what

For folders, the **Access** tab (section 3, admin only) does all of this for you
and shows who gains or loses access before saving. This section explains the
file it writes.

### Folders: `_acl.yaml`

Put an `_acl.yaml` in a folder. It applies to that folder and every folder
below it, until a deeper `_acl.yaml` takes over.

```yaml
# sample_data/docs/engineering/_acl.yaml
default: [group:engineering]                 # everyone in engineering
files:                                       # exceptions for single files
  incident_postmortem_2026_09.md: [group:engineering, group:executives]
  onboarding_checklist.txt: [group:engineering, group:contractors]
```

- Entries are principals: `group:<name>` or `user:<id>`.
- A `files:` entry replaces `default:` for that file (it does not add to it).
- A broken `_acl.yaml` stops the ingest of that source and keeps the previous
  data unchanged. Fix the file; the watcher retries when it changes.

### Database tables: `acl` in the config

```yaml
- name: sales.customers
  acl: [group:all-staff]        # leave it out = visible to nobody
```

Access is per table. To give different people different rows, create database
views (one per audience) and configure each view with its own `acl`.

### Users and groups

Demo users and their groups are in `sample_data/users.yaml`. Groups are always
looked up on the server; a caller cannot claim a group.

Changes to access take effect at the next ingest: within about a minute with the
watcher, or after `oc ingest`.

---

## 6. Add database data

### New rows in a table that is already configured

Just insert them in the source database. The watcher sees the change, re-ingests
that source and rebuilds the graph. If the table is mapped in the ontology, each
new row becomes an entity (for example a new customer).

### A new table

1. **Give the read-only user access** to the table in the source database
   (`GRANT SELECT ...` to the role in your `OC_SAMPLE_PG_URL`).
2. **Add it to the source** in `config/open_context.yaml`:

   ```yaml
   - name: sales.suppliers
     key: [id]                                  # unique key, used in citations
     columns: [name, country, rating, updated_at]   # only these are ever read
     title: "Supplier: {name}"
     modified_column: updated_at                # optional, for freshness
     acl: [group:finance, group:executives]
   ```

   Do not list columns that must stay private; unlisted columns are never read.
3. Wait for the watcher (or run `oc ingest`). The rows are now searchable.
4. To turn the rows into graph entities, continue with section 7.2.

A full worked example, including verifying it as different users, is in
[ontology-exchange.md](ontology-exchange.md), section 2.

---

## 7. Work with the knowledge graph and the ontology

### 7.1 What the ontology is

`config/ontology.yaml` describes what the graph can contain:

```yaml
types:
  Customer:
    description: A customer account.
    properties:
      tier: {datatype: string, enum: [standard, gold, platinum]}
relations:
  account_manager: {domain: Customer, range: Person, cardinality: one}
mappings:
  - source: ops-db
    table: sales.customers
    entity: {type: Customer, key: "{id}", label: "{name}",
             properties: {tier: tier}}
    relations:
      - predicate: account_manager
        target: {type: Person, key: "{account_manager}", label: "{account_manager}"}
mentions:
  types: [Product, Customer]       # find these names inside documents
```

Every entity can be seen only by people who may read **all** the rows it was
built from.

### 7.2 Change the ontology by hand

1. Edit `config/ontology.yaml` (for example, add a mapping for your new table).
2. The watcher notices the change and rebuilds the graph. Or run:

   ```powershell
   uv run --env-file .env oc graph build
   ```

3. Read the output. Rows that do not fit (a value outside an enum, a missing
   required property) are listed as issues and skipped; they are never guessed.
4. Restart the API (or the launcher) once so the new type's name and
   description appear in **Show ontology graph** and `/v1/graph/schema`. The
   entities themselves are searchable right after the rebuild.

If the file is invalid (an unknown type, a column that is not ingested), the
build stops with a message naming the problem, and the previous graph stays.

### 7.3 Let the tools suggest changes

None of these change `ontology.yaml`. Each writes a candidate file that you
review, then copy into `ontology.yaml` by hand.

| You have | Run | Writes |
|---|---|---|
| New tables in the database | `oc ontology draft` | `config/ontology.draft.yaml` |
| The same, with nicer names and descriptions from the local model | `oc ontology draft --llm` | `config/ontology.draft.yaml` |
| New documents | `oc ontology propose` (or the UI button) | `config/ontology.proposed.yaml` |
| A visual editor | `oc ontology export`, edit in TrustGraph or Protégé, then `oc ontology import FILE` | `config/ontology.owl`, then `config/ontology.draft.yaml` |

```powershell
uv run --env-file .env oc ontology draft
uv run --env-file .env oc ontology propose
```

Each command prints what it would add or change (a diff) and any notes. Add
`--force` to overwrite an existing candidate file.

Good to know:

- `propose` sends document text to the model, so it only accepts a **local**
  Ollama server.
- A proposed type has no table behind it yet, so it creates no entities until
  you add a mapping (7.2).
- In this setup `graph.proposal.enabled: true` is on, so the watcher also runs
  `propose` after each re-ingest and refreshes `ontology.proposed.yaml`.
- `oc ontology import` needs an extra package once: `uv sync --extra ml --extra trustgraph`.
- The full test and walkthrough for the OWL exchange is in
  [ontology-exchange.md](ontology-exchange.md).

---

## 8. Connect an AI agent (MCP)

The MCP server runs at `http://127.0.0.1:8001/mcp` (streamable HTTP). Its tools:

| Tool | What it does |
|---|---|
| `search` | Permitted passages with citations and freshness |
| `answer` | A cited answer from the local model, from permitted passages only |
| `get_document` | All permitted passages of one document |
| `submit_feedback` | 👍 / 👎 on a passage |
| `graph_schema` | The types and relations the caller can see |
| `find_entities` | Entities by name |
| `get_entity` | One entity with properties, sources, relations and mentions |

Every tool takes `caller`: the demo user the agent acts for.

**Claude Code:**

```powershell
claude mcp add --transport http open-context http://127.0.0.1:8001/mcp
```

**Clients that only start local (stdio) servers**, such as Claude Desktop, add
this to their MCP config (with the API running):

```json
{
  "mcpServers": {
    "open-context": {
      "command": "uv",
      "args": ["--directory", "D:/Github Repo/KnowledgeIntegrationArchitecture",
               "run", "oc", "mcp", "--transport", "stdio",
               "--api-url", "http://127.0.0.1:8000"]
    }
  }
}
```

Then ask, for example: *"As carol, when does the Polder Foods contract end?
Cite the source."* Ask the same as alice: the agent gets no contract data.

---

## 9. Call the HTTP API

Interactive documentation: http://127.0.0.1:8000/docs. Every call except
`/health` and `/v1/demo-users` needs the `X-OC-User` header.

```powershell
$h = @{ "X-OC-User" = "dave" }
Invoke-RestMethod http://127.0.0.1:8000/v1/search -Method Post -Headers $h `
  -ContentType "application/json" -Body '{"query": "Is the Kestrel K1 still sold?", "k": 3}'
```

```powershell
$h = @{ "X-OC-User" = "carol" }
Invoke-RestMethod http://127.0.0.1:8000/v1/entities/search -Method Post -Headers $h `
  -ContentType "application/json" -Body '{"query": "Polder"}'
Invoke-RestMethod http://127.0.0.1:8000/v1/entities/Customer:3 -Headers $h
```

| Method and path | Purpose |
|---|---|
| `POST /v1/search` | `{query, k}` → passages + hidden count |
| `POST /v1/answer` | `{query, k}` → cited answer (503 if the LLM is off) |
| `GET /v1/documents/{id}` | Permitted passages of one document |
| `POST /v1/feedback` | `{chunk_id, rating, comment?}` |
| `GET /v1/sources` | Sources with your document counts |
| `GET /v1/audit` | Your own audit entries |
| `POST /v1/entities/search` | `{query, type?, k}` → entities + hidden count |
| `GET /v1/entities/{id}` | One entity |
| `GET /v1/graph/schema` | Types and relations you can see |
| `GET /v1/demo-users`, `GET /health` | Identities, liveness |
| `GET /v1/admin/access` | Admin: folders, files, rules and readers (no content) |
| `POST /v1/admin/access/preview` | Admin: who gains or loses access with a new `_acl.yaml` |
| `PUT /v1/admin/access` | Admin: save a folder's `_acl.yaml` (`409` if it changed meanwhile) |
| `POST /v1/admin/upload` | Admin: add one file `{source_id, folder, filename, content_base64, acl?}` |

`401`: missing or unknown user. `404`: not found **or** not allowed (the two look
the same on purpose). `403`: an admin route called by someone outside the
`admins` group. `409`: the file name already exists, or the rules changed since
you loaded them.

---

## 10. Run it day to day

### Logs

With the launcher, each service writes to `logs\`:

| File | Look here when |
|---|---|
| `logs\watch.log` | A new file or row did not show up; it lists each re-ingest with counts |
| `logs\api.log` | Searches or answers fail |
| `logs\ui.log` | The UI misbehaves, or the propose button fails |
| `logs\mcp.log` | An agent cannot connect |

Logs never contain document content or secrets.

### Check quality

```powershell
uv run --env-file .env oc eval
```

prints a table of retrieval quality, staleness checks and **permission
violations** (must be 0) over 37 known questions. A second set covers the extra
PDF test data: `oc eval --golden eval/golden_new_data.yaml`.

### Quick search from the terminal

```powershell
uv run --env-file .env oc search --as alice "deployment rollback"
```

### Reset the sample data

```powershell
uv run python scripts/prepare_sample_data.py
uv run --env-file .env python scripts/seed_sample_db.py
uv run --env-file .env oc ingest
```

To delete the whole database: `docker compose down -v` (then start again; the
launcher re-creates everything on the next run).

---

## 11. Troubleshooting

| Problem | Likely cause | Fix |
|---|---|---|
| A new file does not appear | No `_acl.yaml` covers it, or you are a user it does not include | Add or fix `_acl.yaml`; check with a user who should see it |
| A new file still does not appear after 2 minutes | The watcher is not running, or the format is not supported | Check `logs\watch.log`; run `oc ingest` and read its output |
| "ABORTED AclManifestError" in the logs | A broken `_acl.yaml` | Fix the YAML; the watcher retries when the file changes |
| Add data / Access say "Only the admin demo identity…" | A non-admin identity is selected | Pick **Admin (Data Steward)** |
| Add data or Access tab is missing | The launcher or `oc ui` is still the old version | Close the launcher and start it again |
| Save says the rules "were changed since you loaded them" | Someone (or a hand edit) changed that `_acl.yaml` | Pick the folder again, redo the change, preview, save |
| Access changes do not show in search yet | The watcher has not re-ingested | Wait about a minute, or run `oc ingest` |
| **Answer with LLM** shows a ⚠️ error | Ollama is not running or the model is missing | Start Ollama; `ollama pull qwen2.5:7b` |
| The propose button is greyed out | The UI was started without the `.env` settings | Start it with `uv run --env-file .env oc ui` (the launcher does) |
| A new entity type is not in the ontology diagram | The API loaded the ontology at start-up | Restart the API or the launcher |
| `graph: ... issues=N` | Rows that do not fit the ontology | Read the listed issues; fix the data or the ontology |
| "port already in use" from the launcher | Services from an earlier run are still running | Close the other window, or stop the old `oc` processes |
| `SchemaMismatchError` | The embedding model in the config changed | Use the original model, or start with a fresh database |
| Everything is slow the first time | Models are downloading and loading | Wait; later starts are fast |

---

## 12. Command reference

All commands: `uv run --env-file .env oc <command>`. Add `-v` for more output.

| Command | Does |
|---|---|
| `oc init-db` | Create or update the database schema |
| `oc ingest [--source ID]` | Ingest all sources (or one), then rebuild the graph |
| `oc watch [--interval S] [--once]` | Re-ingest sources when they change (default every 30 s) |
| `oc graph build` | Rebuild the knowledge graph only |
| `oc ontology draft [--llm] [--force] [--stdout]` | Suggest an ontology from the database schema |
| `oc ontology propose [--all] [--force]` | Suggest new types and relations from new documents |
| `oc ontology export [--from FILE] [--out FILE]` | Write the ontology as OWL/Turtle |
| `oc ontology import FILE [--force]` | Merge an edited OWL file into a candidate |
| `oc search --as USER "QUERY" [-k N]` | Search from the terminal |
| `oc eval [--golden FILE] [--json FILE]` | Run the golden evaluation |
| `oc api` / `oc mcp` / `oc ui` | Start the API, MCP server, web UI |
