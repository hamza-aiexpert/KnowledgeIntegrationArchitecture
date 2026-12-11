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
- There is no propose button: new types and relations found in new documents
  are added to the ontology automatically after each ingest (see section 7.3).
- Entities normally come from database tables. To get them from documents too
  (for example a designers folder), see section 7.4.

Try it as different users: Carol sees contracts, Alice sees customers but no
contracts, Dave sees only products.

### Sources and Audit tabs

- **Sources**: each source and how many documents the current identity may read
  in it. Use it to check that a newly added file arrived.
- **Audit**: the current identity's own recent calls (from the UI, MCP or API),
  with how many results were returned and how many were hidden.

### Debug banner: is the knowledge base updating?

With `debug.ingest_status: true` in `config/open_context.yaml` (on in the sample
config, off by default in code), a line marked **DEBUG** under the identity
selector says what ingestion is doing, refreshed every 5 seconds:

| Banner | Meaning |
|---|---|
| ⏳ Change seen in *source* | The watcher noticed a change and ingests it on its next check (about 30 s) |
| 🔄 Updating the knowledge base from *source* | Ingest is running; new or changed files become searchable one by one |
| 🔄 Rebuilding the knowledge graph / Finding entities / Asking the model | Search is already up to date |
| ✅ Up to date | Nothing to do; shows when the watcher last checked |
| ⚠️ The last update stopped before it finished | The watcher or launcher was closed mid-run; it is retried when it runs again |
| ⚠️ The watcher has not checked for changes for … | The watcher is not running, so new files are not picked up |

The banner shows a source name and times only, never file names or counts,
because every user sees it. Set it to `false` for real users.

### Add data and Access tabs (admin only)

These two tabs let you add documents and decide who may read them without
editing any file by hand. Pick **Admin (Data Steward)** as the identity; anyone
else sees only a "view-only" message. The admin reads no documents: these tabs
show file names and rules, never content.

**Add data**

1. Pick a **Folder**.
2. Choose the **File** (`.md`, `.txt`, `.html`, `.pdf`, `.docx`, `.xlsx`; at most
   20 MB).
3. Check **Who may read it**. It is already ticked with whoever can read that
   folder now, so usually you change nothing. Each group lists its members. To
   add one person rather than a group, open **Add specific people**.
4. Press **Add file**.

The message says who can read the new file. It shows up in search in about a
minute. A file with the same name is never replaced: rename yours instead. To
put the file in a new folder, open **Put it in a new subfolder** and type a name.

**Access**

1. Pick a **Folder**. The table shows each file and who can read it.
2. Under **What to change**, keep **All files in this folder**, or pick one file.
3. Tick **Who may read it** (and, if needed, **Add specific people**).
4. Press **Check the change**. Nothing is saved yet: you see who will be able to
   read which files, and who will no longer be able to.
5. If that is right, press **Yes, save**. The button appears only after a check
   that found a change; change a tick and you must check again.

Every save keeps a copy of the old rule in `config\acl_backups\` and is recorded
in the Audit tab. If someone else changed the same folder's rules after you
opened it, the save is refused: pick the folder again and redo it. Search
follows the new rule in about a minute.

---

### Settings tab (admin only)

Choose which language model Open Context uses: **Local Ollama** (nothing leaves
this machine), **OpenAI** (much faster) or **Off** (search only). Pick the
model, then **Save**. Answers use the new model at once; the watcher (ontology
proposals and entities from documents) from its next check.

- **Also send document text to this model …**: proposals and entity extraction
  read every new document, including confidential ones. With OpenAI they only
  run if this box is ticked; the tab warns when it is.
- The OpenAI key is never typed here. Put `OPENAI_API_KEY=…` in `.env` or the
  system environment and restart; the tab says whether it is found.
- The choice is saved in `config/runtime_settings.yaml` and wins over
  `open_context.yaml` and `.env`. Delete the file to go back to the config.
- On this machine it is currently set to OpenAI `gpt-4.1-mini`, documents
  allowed (for faster testing). To go back: Settings → Local Ollama →
  `qwen2.5:7b` → untick the box → Save.

## 4. Add your own documents

The easiest way is the **Add data** tab (section 3, admin only). To do it by hand:

1. Put the file in a folder of a configured folder source. In the sample setup
   that is `sample_data\docs` and its subfolders.
2. Make sure an `_acl.yaml` covers it (section 5). **A file that no `_acl.yaml`
   covers is visible to nobody.**
3. Wait a minute or two. The watcher checks every 30 seconds and ingests a
   change once it has been stable for two checks (so a file that is still copying
   is not read half-written). Only new or changed files are parsed; files that
   did not change are skipped. A large PDF or workbook can take several minutes
   to parse on a CPU, and a file added meanwhile waits for that run to finish.
   The knowledge graph is rebuilt afterwards.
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

The commands below write a candidate file that you review, then copy into
`ontology.yaml` by hand. The one automatic path is the watcher's proposal from
new documents (next list).

| You have | Run | Writes |
|---|---|---|
| New tables in the database | `oc ontology draft` | `config/ontology.draft.yaml` |
| The same, with nicer names and descriptions from the local model | `oc ontology draft --llm` | `config/ontology.draft.yaml` |
| New documents | `oc ontology propose` (the watcher also does this, and applies it) | `config/ontology.proposed.yaml` |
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
  you add a mapping (7.2), or turn on entities from documents (7.4).
- In this setup `graph.proposal.enabled: true` and `auto_apply: true` are on, so
  after each re-ingest the watcher runs `propose` and **adds the new types and
  relations to `ontology.yaml` itself** (D60). It only adds: existing entries,
  mappings, mentions and your comments are never changed. Each time, the
  previous file is copied to `config/ontology_backups/`, and `logs\watch.log`
  says `ontology updated: …`. The graph is rebuilt on the next check, and the
  API picks up the new file without a restart.
- To undo an automatic change, copy the newest file from
  `config/ontology_backups/` back over `config/ontology.yaml` (or
  `git checkout -- config/ontology.yaml`). To review by hand instead, set
  `auto_apply: false`: the watcher then only writes `ontology.proposed.yaml`.
- `oc ontology import` needs an extra package once: `uv sync --extra ml --extra trustgraph`.
- The full test and walkthrough for the OWL exchange is in
  [ontology-exchange.md](ontology-exchange.md).

### 7.4 Entities from documents (prototype)

Normally only table rows become graph entities. With this switch the local
model also reads documents and finds entities in them, for example the
designers described in a `designers/` folder you added through **Add data**.

1. Make sure the ontology has the types, for example:

   ```yaml
   types:
     Designer:
       description: A person on the design team.
       properties:
         specialty: {datatype: string}
         level: {datatype: string, enum: [junior, senior, lead]}
     Project:
       description: A design project.
   relations:
     works_on: {domain: Designer, range: Project}
   ```

   The watcher's proposal may already have added similar types (it may also
   file designers under the existing `Person`). For types that a table builds
   (Product, Customer, Contract) documents never create entities; a name such
   as `Northwind Logistics` links to the existing one instead.
2. In `config/open_context.yaml` set `graph.extraction.enabled: true`. To read
   only some types, add `types: [Designer, Project]`.
3. Restart `oc watch` (or the launcher). Each check reads up to 3 documents
   (about a minute each with local `qwen2.5:7b`, a few seconds with OpenAI) and
   rebuilds the graph. `logs\watch.log` says
   `entities from documents: …`, and the debug banner shows *Finding entities in
   documents*. To run it at once: `uv run --env-file .env oc graph extract --limit 10`.
4. In the **Knowledge graph** tab, find `Ayesha` (or another name). The entity
   shows the document it came from.

Good to know:

- Access follows the document: a designer named only in an HR-only file is
  seen only by HR. A project named in two files needs both.
- The model's answer is checked: only declared types, properties and
  relations; the name and each value must appear in the document. It can still
  get a type wrong, and the same person spelled two ways becomes two entities.
- Changing a document makes its entities disappear until it is read again;
  deleting it removes them. Changing the extractable types re-reads everything.
- Document text goes only to the local Ollama server, unless an admin chose
  OpenAI and allowed documents in the **Settings** tab.

**With TrustGraph instead (prototype, D63).** A local TrustGraph can do the
extraction instead of our own prompt. Set it up once as described in
`deploy\trustgraph\README.md`, then:

```powershell
powershell -File deploy\trustgraph\run.ps1 up
$env:OC_TRUSTGRAPH_TOKEN = powershell -File deploy\trustgraph\run.ps1 token
```

and set `graph.extraction.engine: trustgraph` in `config/open_context.yaml`
(restart the watcher from the same window, so it has the token). Everything
else above stays the same: the same checks, the same ACLs. TrustGraph's
Workbench at http://127.0.0.1:8888 shows what it stored. On the three demo
designer files it took about 35 seconds per document with OpenAI behind it
(our own prompt: about 7). TrustGraph keeps a copy of every document it was sent;
`run.ps1 purge` deletes it.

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
| `logs\ui.log` | The UI misbehaves |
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
| A new file is not found right after adding it | The watcher is still processing another large file (for example a long PDF), or the launcher was closed before it finished | Wait and check `logs\watch.log` for `re-ingested`; keep the launcher open, or run `oc ingest` |
| A new file still does not appear after 2 minutes | The watcher is not running, or the format is not supported | Check `logs\watch.log`; run `oc ingest` and read its output |
| "ABORTED AclManifestError" in the logs | A broken `_acl.yaml` | Fix the YAML; the watcher retries when the file changes |
| Add data / Access say "Only the admin demo identity…" | A non-admin identity is selected | Pick **Admin (Data Steward)** |
| Add data or Access tab is missing | The launcher or `oc ui` is still the old version | Close the launcher and start it again |
| Save says the rules "were changed since you loaded them" | Someone (or a hand edit) changed that `_acl.yaml` | Pick the folder again, redo the change, check, save |
| Access changes do not show in search yet | The watcher has not re-ingested | Wait about a minute, or run `oc ingest` |
| **Answer with LLM** shows a ⚠️ error | Ollama is not running or the model is missing | Start Ollama; `ollama pull qwen2.5:7b` |
| The ontology gained a type you do not want | The watcher applied a proposal (D60) | Delete it from `ontology.yaml` (or restore a file from `config/ontology_backups/`); set `graph.proposal.auto_apply: false` to stop automatic changes |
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
| `oc graph extract [--limit N]` | Find entities in documents with the local model, then rebuild (needs `graph.extraction.enabled`) |
| `oc ontology draft [--llm] [--force] [--stdout]` | Suggest an ontology from the database schema |
| `oc ontology propose [--all] [--force]` | Suggest new types and relations from new documents |
| `oc ontology export [--from FILE] [--out FILE]` | Write the ontology as OWL/Turtle |
| `oc ontology import FILE [--force]` | Merge an edited OWL file into a candidate |
| `oc search --as USER "QUERY" [-k N]` | Search from the terminal |
| `oc eval [--golden FILE] [--json FILE]` | Run the golden evaluation |
| `oc api` / `oc mcp` / `oc ui` | Start the API, MCP server, web UI |
