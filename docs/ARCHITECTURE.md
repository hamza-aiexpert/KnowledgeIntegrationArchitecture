# Open Context: architecture

This document explains how Open Context is built and why. The step-by-step
usage guide is [USER_GUIDE.md](USER_GUIDE.md), the project status is in
[HANDOVER.md](HANDOVER.md), and every design choice has a numbered entry
(D1–D56) in [decisions.md](decisions.md).

---

## 1. What problem it solves

A company's knowledge sits in two kinds of places:

- **unstructured** files: policies, runbooks, PDFs, Word and Excel files;
- **structured** databases: products, customers, contracts.

An AI agent needs both, but it must never see something the person it works
for may not see. Open Context is the layer between the data and the agents. It:

1. **integrates** both kinds of data into one index;
2. **keeps provenance**: every passage and every graph fact knows its source,
   location, modification time and freshness;
3. **enforces permissions** inside the database query itself, so restricted
   content never reaches application code, the API, MCP or the UI;
4. **serves** the result to agents (MCP), programs (HTTP API) and people (web UI);
5. adds a **knowledge graph** shaped by an **ontology**, built from the same
   index and filtered by the same permissions.

### The rules every component follows

These come from the project's quality bar and are tested (section 9):

| Rule | What it means in the code |
|---|---|
| Security and correctness before features | A feature that would weaken a rule is not built, or is flagged first |
| Never bypass the ACL filter | Filtering happens in SQL; there is no "admin" read path in the request APIs |
| Never return content without provenance | Every hit and graph item carries a citation and freshness, enforced by the response models |
| Never send restricted content to any client | Not even to the UI to be hidden there; a recorded-traffic test checks this |
| Never log secrets | Connection strings and keys come from the environment and are never printed; logs name sources and counts, not content |
| Default deny | A missing or empty ACL means nobody may read it |
| "Not found" equals "forbidden" | A caller cannot tell a forbidden id from a missing one |

---

## 2. The big picture

```
        PEOPLE              AGENTS                 PROGRAMS          OPERATOR
           │                  │                       │                 │
   ┌───────▼───────┐  ┌───────▼────────┐              │      ┌──────────▼──────────┐
   │  Gradio UI    │  │  MCP server    │              │      │  oc CLI / launcher  │
   │  (oc ui)      │  │  (oc mcp)      │              │      │  ingest · watch ·   │
   │  :7860        │  │  :8001/mcp     │              │      │  graph · ontology · │
   └───────┬───────┘  └───────┬────────┘              │      │  eval · search      │
           │   HTTP + X-OC-User header                │      └──────────┬──────────┘
           └──────────────────┼───────────────────────┘                 │
                      ┌───────▼────────┐                                │
                      │  HTTP API      │  FastAPI, :8000                │
                      │  (oc api)      │  validation, Host check        │
                      └───────┬────────┘                                │
                      ┌───────▼─────────────────────────────┐           │
  ACCESS LAYER ─────► │          ContextService             │ ◄── oc eval
                      │ identity → principals · validation  │
                      │ audit · feedback · answer()         │
                      └──┬──────────┬──────────┬─────────┬──┘
                         │          │          │         │
                 HybridRetriever  Document  GraphReader  LLM provider
                 (search)         Reader    (entities)   (Ollama, local)
                         │          │          │
  STORE ─────────────────▼──────────▼──────────▼───────────────────────────────┐
  │  PostgreSQL 17 + pgvector (one database)                                   │
  │  sources · documents · chunks (text, ACL, vector, tsv) · audit_log ·       │
  │  feedback · graph_entities/relations/mentions · ingest_state ·             │
  │  ontology_proposal_state · oc_meta                                         │
  └────────────────────────────▲──────────────────────────▲────────────────────┘
                               │                          │
  INGESTION ────── IngestPipeline                    GraphBuilder
                   Connector → Parser → Chunker      ontology.yaml + stored rows
                   → Embedder → PgStore              → entities, relations, mentions
                               ▲
                   ┌───────────┴────────────┐
                   │ FolderConnector        │  files + _acl.yaml
                   │ PostgresConnector      │  read-only snapshot of chosen columns
                   └───────────▲────────────┘
                               │
  SOURCES ──────── company documents (md, txt, html, pdf, docx, xlsx)
                   operational databases (tables and views)
```

Two ideas hold it together:

- **One core.** Every request, from any client, goes through `ContextService`
  (`src/open_context/core/service.py`). It is the only place that turns an
  identity into principals, calls the retrievers, writes the audit log and
  calls the LLM. The UI and the MCP server are thin HTTP clients of the API
  and contain no access logic.
- **One store.** Documents, passages, vectors, the full-text index, ACLs, the
  graph, the audit log and the ingest state all live in one PostgreSQL
  database. A single SQL statement can therefore rank, filter by ACL and
  return provenance together, and every write is an ordinary transaction.

---

## 3. Layers and components

The code is split into layers. Each layer talks to the next through a small
interface (`core/interfaces.py`, Python `Protocol`s), so a part can be swapped
without touching the others.

| Layer | Job | Main code |
|---|---|---|
| **L1 Ingestion** | Read sources, attach ACLs, parse, chunk, embed, store | `core/connectors/`, `core/parsers/`, `core/ingest/`, `core/embeddings/` |
| **L2 Store** | Persist everything; schema migrations | `core/store/` (PgStore, migrations 001–005) |
| **L3 Retrieval** | Hybrid search, document reads, graph reads, all ACL-filtered in SQL | `core/retrieval/`, `core/graph/reader.py` |
| **L4 Service** | Identity, policy, validation, audit, feedback, answers | `core/service.py`, `core/identity.py`, `core/policy.py`, `core/audit.py`, `core/feedback.py`, `core/llm.py` |
| **L5 Access** | API, MCP, UI, CLI | `api/`, `mcp_server/`, `ui/`, `cli.py` |
| **Knowledge** | Ontology model, graph build, ontology authoring tools | `core/ontology*.py`, `core/graph/builder.py` |
| **Operations** | Change detection, eval, launcher | `core/ingest/watch.py`, `eval/`, `scripts/launcher.py` |

### Interfaces and their implementations

| Interface | Implementation | Notes |
|---|---|---|
| `Connector` | `FolderConnector`, `PostgresConnector` | Yields `RawDocument`s with ACL and modification time |
| `Parser` | Markdown, plain text, HTML parsers; `DoclingParser` for PDF, DOCX, XLSX | Docling runs locally, OCR off |
| `Embedder` | `SentenceTransformerEmbedder` (`BAAI/bge-small-en-v1.5`, 384 dimensions); `FakeEmbedder` | The fake one is deterministic, for tests and offline use |
| `DocumentStore` | `PgStore` | Atomic replace per document |
| `Retriever` | `HybridRetriever` | Vector + full-text + RRF in one SQL statement |
| `AccessPolicy` | `PrincipalOverlapPolicy` | Caller may read an item if its ACL shares a principal with the caller |
| `DocumentReader` | `PgDocumentReader` | Permitted passages of one document |
| `LLMProvider` | `OllamaProvider` (local, configured); `OpenAIProvider` (present, not configured) | Only used for answers and ontology tools |

---

## 4. Data flows

### 4.1 Ingestion: from a source to searchable passages

```
 source ──► Connector ──► RawDocument ──► Parser ──► sections ──► Chunker ──► chunks
            (+ ACL,        (bytes or       (Docling      (title,      (≈1200 chars,
             mtime)         row text)       or text)      headings,     150 overlap,
                                                          pages)        never across
                                                                        sections)
                                                                           │
                       PgStore.replace_document  ◄── Embedder (vectors) ◄──┘
                       (one transaction: document + chunks + ACL)
```

1. **Connector.**
   - `FolderConnector` walks the folder. Each file's ACL comes from the nearest
     `_acl.yaml` (a `files:` entry overrides `default:`). A file that no
     manifest covers gets an empty ACL: nobody can read it. A malformed
     manifest stops the run before anything changes.
   - `PostgresConnector` opens one `READ ONLY, REPEATABLE READ` transaction
     with a statement timeout. It selects only the configured columns (other
     columns, such as `internal_risk_notes` in the sample, are never read) and
     turns each row into a document of `column: value` lines. Each table also
     gets a schema document. The ACL is set per table in the config. The
     connection string comes from an environment variable and is never logged.
2. **Parser.** Docling converts PDF, DOCX and XLSX (sheets become Markdown
   tables) into sections with headings and page numbers. Markdown, text and
   HTML have small built-in parsers.
3. **Chunker.** Splits sections into passages of about 1,200 characters with
   150 overlap. Each passage keeps its location (page, heading path, table,
   row key) for citations.
4. **Embedder.** Computes a 384-dimension vector per passage, locally on the
   CPU.
5. **Store.** Each document and all its passages are replaced in one
   transaction, ACL included, so a reader sees the old version or the new one,
   never a mix. Documents that disappeared from the source are removed.

**Unchanged documents are skipped (D58).** Each run still reads the whole
source, but a document whose content hash, ACL, media type, modification time,
metadata and chunking settings all equal the stored version is not parsed,
embedded or rewritten. Adding one file to a folder that holds a long PDF
therefore parses only the new file. Any difference, including an ACL change
alone, rewrites that document in full.

**Failure handling (fail closed).** If one document fails to parse, it is
removed rather than left with an old, possibly looser ACL. If the connector
fails (missing table, bad manifest), the whole run stops and nothing is
removed or replaced.

**Freshness.** Each document records when the source last changed (file time
or a configured `modified_column`) and when it was ingested. At query time a
result is marked **STALE** if it is older than its source's `stale_after_days`.

After the sources, `oc ingest` rebuilds the knowledge graph (4.4).

### 4.2 Search: a question becomes permitted, cited passages

```
 caller ──► API ──► ContextService
                     1. resolve identity  alice → [user:alice, group:engineering, group:all-staff]
                     2. validate the request
                     3. HybridRetriever.search(query, principals, k)
                           ┌─────────────────────── one SQL statement ───────────────────────┐
                           │ vector top 50  (HNSW, cosine)   WHERE chunks.acl && principals │
                           │ keyword top 50 (full-text)      WHERE chunks.acl && principals │
                           │ fuse with reciprocal-rank fusion (k = 60), take top k           │
                           │ join document + source → citation + freshness                  │
                           └─────────────────────────────────────────────────────────────────┘
                     4. optional hidden count (number only)
                     5. write an audit row (who, what, returned ids, hidden count, status)
 caller ◄── hits: text + citation (source, document, page/heading/row) + freshness
```

- The ACL check is **inside** both candidate lists, not applied afterwards.
  So the top k is always filled with permitted passages, and restricted text
  never leaves PostgreSQL.
- pgvector's `iterative_scan = strict_order` keeps scanning the vector index
  until enough permitted rows are found.
- The **hidden count** is computed by a second statement that only counts how
  many of the top results the caller could not see. It can be turned off
  (`retrieval.report_hidden_count: false`).
- If the audit write fails, the request fails.

### 4.3 Answers: the LLM sees only what the caller may see

```
 question ──► search as the caller (4.2) ──► permitted passages, numbered [1]..[n]
          ──► prompt: "answer only from these passages, cite [n]" ──► local Ollama
          ──► check the reply: does it cite at least one passage?
                 yes → status "answered": text + cited sources
                 no  → withheld ("uncited"), or "no_answer" / "no_sources"
```

The model is local (Ollama, `qwen2.5:7b` in this setup), so no passage leaves
the machine. Because the prompt is built only from the caller's permitted
passages, the model cannot leak what it never received. A permitted document
could still try to mislead the model (prompt injection); the citations let a
person check the answer.

### 4.4 Knowledge graph: ontology + rows → entities, relations, mentions

```
 config/ontology.yaml                         stored row documents (metadata.values)
   types:     Product, Customer, Person,      stored chunks (text)
              Contract (typed properties)              │
   relations: account_manager, contract_with           │
   mappings:  table → type, column → property  ────────┤
   mentions:  which types to find in text              ▼
                                              GraphBuilder (one transaction)
                                              ├─ entities   (with source document ids)
                                              ├─ relations  (with source document ids)
                                              └─ mentions   (entity found in a chunk)
```

- **The ontology** (`config/ontology.yaml`) is the schema: entity types with
  typed properties (string, integer, number, date, boolean, enums, required),
  relations with domain, range and cardinality, and **mappings** that say
  which table rows become which entities. At load time it is checked against
  the source config, so it cannot map a column that is not ingested.
- **The builder** reads only what ingestion already stored. It never connects
  to the source database. Bad rows (a value outside an enum, a missing
  required property, a duplicate, an ambiguous relation target) are skipped
  and reported, never guessed.
- **Mentions** link an entity to passages that contain its name or alias
  (exact, case-insensitive word match).
- The whole graph is rebuilt in one transaction, so readers see the old graph
  or the new one.

**Who may see a graph item.** Graph rows have no ACL of their own. Each entity
and relation stores the ids of the documents it was built from, and the SQL
function `oc_docs_visible(doc_ids, principals)` shows it only if the caller may
read **every one** of those documents (intersection, not union).

```
 Contract C-2026-001  built from: contract row (finance, executives)
 contract_with → Customer:1  built from: the same contract row
 Customer:1  built from: customer row (all-staff)

 carol (finance)     sees the contract, the relation and the customer
 alice (engineering) sees the customer only; the contract and the relation do not exist for her
 dave (contractors)  sees neither
```

A relation also needs both of its ends to be visible; a mention also needs the
caller to read the passage. Combining sources therefore makes an item harder
to see, never easier. A deleted source document hides what it produced.

**Entities from documents (prototype, D61).** With `graph.extraction.enabled`,
the watcher (or `oc graph extract`) sends a few documents per poll to the local
Ollama model with the ontology's types, newest documents first. The reply is checked (declared
types, properties and relations only; the name and property values must occur
in the text) and stored per document in `graph_extractions` with the document's
content hash. A name that matches an entity built from rows refers to it and
leaves it unchanged; types that a table builds are never created from
documents. Other entities get ids like `Person:doc-Ayesha-Khan` and the
document as their only source, so the same rule applies: a designer listed in
an HR-only file is visible to HR only. A
changed document's entities disappear until it is read again.

**TrustGraph as the extraction engine (prototype, D63).** With
`graph.extraction.engine: trustgraph` the same step sends each due document to a
local TrustGraph (Cassandra graph store, `deploy/trustgraph/`) instead of our
prompt. Our ontology goes into TrustGraph's config as OWL (JSON-LD); a flow from
its `ontology` blueprint chunks and extracts; the triples come back through
TrustGraph's provenance (document <- chunk <- subgraph `tg:contains` triple) and
are checked by the same code as above before they reach `graph_extractions`.
TrustGraph keeps its own copy, so each distinct ACL gets its own collection, the
ports are bound to 127.0.0.1, documents go under hashed ids, and only Open
Context holds the token. Nothing changes after `graph_extractions`.

### 4.5 Keeping the index current: `oc watch`

```
 every 30 s, for each source:
   fingerprint = hash(config of the source + content signature)
       folder:   path, size and mtime of every file (incl. _acl.yaml), nothing read
       postgres: hash of the documents the read-only connector would yield
   compare with ingest_state (stored after the last clean ingest)
       same              → nothing to do
       different, new    → remember it, wait one more poll (file may still be copying)
       different, stable → re-ingest this source → rebuild the graph
                           → (optional) propose ontology additions from the new text
```

- `oc ingest` and `oc watch` share one `IngestRunner` and a PostgreSQL advisory
  lock, so they never write at the same time.
- The fingerprint is taken **before** the run. A change made during the run is
  picked up by the next poll.
- A source whose ingest failed is not retried until it changes again.
- The state lives in the database, so changes made while the watcher was off
  are found when it starts.
- The launcher starts the watcher automatically.
- **Debug status (D59).** The worker writes its phase (`waiting`, `ingesting`,
  `graph`, `proposal`, `idle`) and the source id to the one-row
  `ingest_activity` table. `GET /v1/status/ingest` reads it when
  `debug.ingest_status` is on; a working phase whose advisory lock is no longer
  held is reported as `interrupted`, and an idle watcher that missed three polls
  as `stopped`. The UI shows it as a banner. No file names or counts are stored,
  because the banner is shown to every user.

### 4.6 Ontology authoring: candidates, and automatic additions from documents

Three tools write **candidate** files for a person to review. One path changes
the ontology on its own: with `graph.proposal.auto_apply`, the watcher adds
what `propose` found (D60).

```
                 ┌──────────────── config/ontology.yaml (authoritative) ───────────────┐
                 │                                                                     │
  database ──► oc ontology draft [--llm] ──► ontology.draft.yaml    ┐                  │
  schema       (tables, keys, foreign keys,   (local LLM may only   │                  │
               enums; optional naming pass)    rename/describe)     │  person reviews, │
                                                                    ├─ then merges ────┘
  new chunks ► oc ontology propose ─────────► ontology.proposed.yaml│  by hand
               (local Ollama suggests new      (new types/relations │
                types and relations)            only, no mappings)  │
                                                                    │
  OWL editor ◄ oc ontology export ─► .owl ─► (TrustGraph / Protégé) │
             ► oc ontology import ─────────► ontology.draft.yaml    ┘
```

- **draft**: reads the PostgreSQL catalog of the configured tables and
  proposes types, properties, keys and relations. With `--llm`, the local model
  may only rename items and write descriptions, from schema names alone.
- **propose**: sends passages that were not proposed on before (tracked by
  content hash in `ontology_proposal_state`) to the **local** Ollama model,
  which suggests new types and relations. Only a loopback Ollama URL is
  accepted, because document text is sent. It runs from the CLI, or after each
  re-ingest when `graph.proposal.enabled` is on (there is no UI button: its
  result named types found in documents the clicking user might not be allowed
  to read). With `auto_apply` the watcher then **adds** the new types and
  relations to `ontology.yaml`: text inserted at the end of the `types:` and
  `relations:` sections (comments kept), validated with the loader, checked to
  change nothing else, previous file backed up, atomic replace. The next poll
  rebuilds the graph, and the API reloads the file when it changes. A proposed
  type has no table mapping, so it builds no entities until someone maps a
  table to it.
- **export / import**: exchange the vocabulary as OWL/Turtle with TrustGraph
  Workbench or Protégé. Import merges edits back into a candidate draft.

Every candidate is validated with the same loader the application uses. Only
the watcher's add-only step (when `auto_apply` is on) changes `ontology.yaml`
without a person.

---

### 4.6b Choosing the model: the Settings tab (D62)

```
 UI "Settings" tab ──► PUT /v1/admin/settings/llm (admins, audited)
                         └─► config/runtime_settings.yaml  (provider, model,
                             allow_remote_documents; never the key)
 API: ContextService rebuilds its LLM when the file's mtime changes
 Watcher: load_settings() on every check → proposals and extraction follow
 precedence: open_context.yaml < OC_LLM_* env < runtime_settings.yaml
```

Proposals and extraction send document text regardless of ACLs, so they run
on OpenAI or a remote Ollama only with `allow_remote_documents` (otherwise
`require_local_llm` refuses). Answers only ever send the caller's permitted
passages, whichever provider is chosen.

### 4.7 Admin: adding files and changing access from the UI

```
 UI "Add data" / "Access" tab ──► API /v1/admin/* ──► ContextService
                                                        │ caller in admin.group?  no → 403 (audited)
                                                        ▼
                                                   FolderAdmin (core/folder_admin.py)
   overview: folders, files, rules, readers (names only, never content)
   preview:  FolderConnector with the proposed _acl.yaml swapped in → who gains / loses
   save:     version (hash) matches? → back up old _acl.yaml → atomic write
   upload:   safe name and path, supported type, size limit, never overwrite
             → write the rule first → then the file
                                                        │
                                                        ▼
                                  oc watch sees the change → normal ingest (4.1, 4.5)
```

- The admin is a demo identity in the `admins` group (configurable as
  `admin.group`), and is in no reader group. The admin screens return file
  names and rules, never document text.
- Previews use the same ACL resolution as ingestion, so what the preview says
  is what the next ingest does.
- A save is refused (`409`) if the `_acl.yaml` changed since it was loaded. The
  old file is copied to `admin.backup_dir` (`config/acl_backups/`) first.
- Writes use a dot-prefixed temporary file and a rename. The connector skips
  dotfiles, so a half-written file is never ingested.
- An upload's rule is written before the file, so the file is never readable
  under a wider rule. If a folder has no `_acl.yaml` of its own and one file
  gets a special rule, the new manifest copies the inherited default so the
  other files keep their access.
- The UI keeps it simple: **Add data** pre-ticks the folder's current readers
  (unchanged ticks leave the rule alone); **Access** changes one thing at a
  time (the whole folder or one file), runs the preview as **Check the change**
  and shows **Yes, save** only when something changes. The UI code is
  `ui/admin_tabs.py` (layout, events) and `ui/admin_views.py` (formatting).
- Nothing is ingested here: the watcher (or `oc ingest`) applies the change, with
  all its fail-closed rules. Until then search uses the previous rules.

## 5. Identity and permissions in detail

```
 X-OC-User: alice  (or the MCP "caller" argument, or the UI identity selector)
        │
        ▼  IdentityDirectory (sample_data/users.yaml), resolved on the server
 principals = { user:alice, group:engineering, group:all-staff }
        │
        ▼  every SQL query that returns content
 chunks.acl && principals                      (passages: overlap)
 oc_docs_visible(item.source_document_ids, p)  (graph: every source readable)
```

- Groups are always resolved on the server; a caller cannot claim a group.
- ACLs are stored on every document and every passage and copied at ingest,
  so changing an `_acl.yaml` or a table's `acl` takes effect at the next
  ingest (or within about a minute with `oc watch`).
- Responses for forbidden and missing items are identical (404 / "not found").
- Hidden counts are numbers only, never titles or text.
- **Limit:** the identity is a demo identity, not authentication. Anyone who can
  reach the services can claim to be anyone, which is why everything binds to
  `127.0.0.1`. Real authentication (OIDC, MCP authorization) is a next step.

---

## 6. Data model

| Table | Holds | Written by |
|---|---|---|
| `sources` | id, kind, description, staleness threshold, last ingest time | ingest |
| `documents` | id, source, URI, title, media type, content hash, modified and ingested times, `acl text[]`, metadata (row values for the graph) | ingest |
| `chunks` | text, heading context, location (jsonb), times, `acl text[]`, `embedding vector(384)`, generated `tsv`; HNSW, GIN(tsv), GIN(acl) indexes | ingest |
| `audit_log` | user, principals, action, channel, query or target, returned ids, hidden count, status, duration | every service call |
| `feedback` | rating, comment, chunk snapshot | `submit_feedback` |
| `graph_entities` | id (`Type:key`), type, label, aliases, properties, source document ids | graph build |
| `graph_relations` | subject, predicate, object, source document ids | graph build |
| `graph_mentions` | entity, chunk, match position | graph build |
| `ingest_state` | fingerprints of sources and the ontology (hashes only) | ingest, watch |
| `ontology_proposal_state` | content hashes of passages already sent for proposals | ontology propose |
| `oc_meta` | schema version, embedding model and dimension | migrations |

Migrations are numbered SQL files (`core/store/migrations/001–005`), applied
in order under an advisory lock. The embedding model and dimension are pinned:
pointing an existing store at a different model fails with a clear error
instead of mixing vectors.

---

## 7. Processes, ports and deployment

| Process | Command | Port (127.0.0.1) | Talks to |
|---|---|---|---|
| Database | `docker compose up -d db` | 5433 | — |
| API | `oc api` | 8000 | database, Ollama |
| MCP server | `oc mcp --transport streamable-http` | 8001 (`/mcp`) | API |
| Web UI | `oc ui` | 7860 | API only |
| Watcher | `oc watch` | — | database, sources, Ollama (proposals) |
| LLM | Ollama | 11434 | — |

- **Windows one-click:** `OpenContext.exe` (built from `scripts/launcher.py`)
  starts Docker Desktop and the database, prepares and ingests the sample data
  on the first run, then starts API, MCP, UI and watcher, writes `logs/*.log`
  and opens the browser. Closing it stops the services.
- **uv:** each process in its own terminal (see the user guide).
- **Docker Compose:** `db`, `setup`, `api`, `mcp`, `ui`, plus `ingest` and
  `eval` as tools. Written, but not yet verified end to end.
- Every port is published on `127.0.0.1` only, and the API, UI and MCP server
  reject unexpected `Host` headers (protection against DNS rebinding).

---

## 8. Technology choices

| Need | Choice | Why |
|---|---|---|
| Language and tooling | Python 3.12, uv, Ruff, mypy `--strict` | One ecosystem for ML, web and tests; strict types catch mistakes early |
| Store, vectors, full text | PostgreSQL 17 + pgvector | ACL, vector and keyword filtering in one SQL statement and one transaction |
| Document parsing | Docling (local, OCR off) | PDF, DOCX and XLSX with page and heading structure, no cloud service |
| Embeddings | sentence-transformers, `bge-small-en-v1.5` | Small, good English retrieval quality, runs on CPU |
| API | FastAPI + Pydantic v2 | Typed request and response models; provenance fields are required by the models |
| Agent access | Official MCP Python SDK (streamable HTTP and stdio) | Standard protocol for agent tools |
| UI | Gradio, mounted on FastAPI | Fast to build; it calls the API like any other client |
| LLM | Ollama with `qwen2.5:7b` | Local: no content leaves the machine |
| Ontology exchange | OWL/Turtle (rdflib only for import) | Opens in TrustGraph Workbench and Protégé |

A list of every open-source component and its license is in
[research_answers.md](research_answers.md), section 6.

---

## 9. How correctness and security are checked

| Check | Where |
|---|---|
| Leak suites with a hand-written "who sees what" matrix and canary strings, for folders, PostgreSQL and the graph | `tests/permissions/` |
| ACL change followed by re-ingest; table removed from the config | `tests/permissions/` |
| The UI process never *receives* hidden content (recorded HTTP traffic) | `tests/ui/test_ui.py` |
| Graph intersection rule, including an entity built from sources with different ACLs | `tests/permissions/test_graph_leaks.py` |
| Watcher: new, changed and deleted files and rows, ACL changes, broken sources, the lock, log content | `tests/integration/test_watch.py` |
| Admin tabs: non-admins get 403 and change nothing, path traversal, no overwrite, rule-before-file, inherited default kept, preview matches ingest, version conflicts, backups, audit, no content returned | `tests/unit/test_folder_admin.py`, `tests/api/test_admin_api.py`, `tests/ui/test_ui.py` |
| Golden evaluation: retrieval quality, staleness flags and **permission violations** | `oc eval`, `eval/golden.yaml`, [eval_results.md](eval_results.md) |
| Mutation checks by hand: removing an ACL filter or widening the graph rule makes the suites fail | decisions D17, D48 |

---

## 10. Extending it

| To add | Do this |
|---|---|
| A new document folder | Add a `folder` source in `config/open_context.yaml`, with `_acl.yaml` files |
| A new database table | Add it under a `postgres` source with `key`, `columns` and `acl`; map it in `ontology.yaml` if it should become entities (the user guide walks through it) |
| A new file format | Implement the `Parser` protocol and register its media type |
| A new kind of source | Implement the `Connector` protocol (yield `RawDocument`s with ACLs) |
| Another embedding model | Implement `Embedder`; it needs a fresh store (the model is pinned) |
| Another LLM | Implement `LLMProvider`; answers then send permitted passages to it, so check where it runs |

Not built yet, and the main next steps: real authentication, row-level ACLs
for databases, change data capture for databases, a relevance cutoff, and an
end-to-end verified Docker setup. See [HANDOVER.md](HANDOVER.md), section 13.
