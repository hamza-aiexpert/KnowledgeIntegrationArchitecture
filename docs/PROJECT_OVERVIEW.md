# Open Context: project overview

**Author:** Syed Muhammad Hamza · AI Engineer · [m.hamza.aiexpert@gmail.com](mailto:m.hamza.aiexpert@gmail.com)
**Type:** Solo project, designed and built end to end
**Domain:** Knowledge integration, Retrieval-Augmented Generation (RAG), AI agents, access control

This document explains what I built, the problem it solves, the architecture I chose,
the tools I used and why, and the engineering decisions behind it. For the step-by-step
setup see the [README](../README.md) and the [user guide](guides/USER_GUIDE.md); for the
full technical design see [architecture/ARCHITECTURE.md](architecture/ARCHITECTURE.md).

---

## 1. The problem

Organisations want AI agents that can answer questions from company knowledge. That
knowledge is spread across:

- **unstructured documents**: policies, runbooks, postmortems, PDFs, Word and Excel files;
- **structured databases**: products, customers, contracts, leads.

Most RAG prototypes put everything into one vector index and let the model see all of it.
That is unacceptable in a real company: an engineer's assistant must not quote the HR
salary bands, and a contractor's assistant must not reveal an acquisition plan, even by
accident and even in a hint.

**Goal:** build a self-hostable integration layer that unifies structured and unstructured
data, keeps provenance for every fact, and guarantees that each user (and every agent acting
for them) can only ever retrieve what they are allowed to read.

---

## 2. What I built

**Open Context**, a permission-aware context layer with four ways in:

| Channel | For | Technology |
|---|---|---|
| MCP server | AI agents (Claude Code, Claude Desktop, any MCP client) | Official MCP Python SDK v2 |
| REST API | Programs and integrations | FastAPI |
| Web UI | People (search, cited answers, knowledge graph, admin console) | Gradio |
| `oc` CLI | Operators (ingest, watch, graph, ontology, eval) | Python |

### Capabilities

1. **Data integration**: ingestion of folders (Markdown, text, HTML, PDF, DOCX, XLSX) and
   PostgreSQL tables and views into one index, each passage tagged with its source,
   citation location, modified time, ingest time and access-control list.
2. **Permission-aware hybrid search**: vector similarity (pgvector, HNSW) and full-text
   search fused with Reciprocal Rank Fusion, with the ACL check **inside the same SQL
   statement**, so restricted content never leaves the database.
3. **Cited LLM answers**: a local LLM (Ollama, Qwen2.5) writes answers with `[n]` citations
   from the caller's permitted passages only; an answer that cites nothing is withheld.
4. **Knowledge graph and ontology**: a YAML ontology defines entity types and relations;
   the graph is built from database rows and, optionally, from documents through LLM entity
   extraction or a TrustGraph engine. An entity is visible only if the caller may read
   **every** document it came from.
5. **Ontology tooling**: draft an ontology from the database schema, propose additions from
   new documents with a local LLM, and exchange it as OWL/Turtle with TrustGraph and Protégé.
6. **Live updates**: `oc watch` detects new, edited, renamed or deleted files, ACL changes,
   changed rows and config changes, and re-ingests only what changed.
7. **Governance**: an audit log of every call (channel, query, returned and hidden counts),
   per-result feedback, and an admin console to upload data and change folder access with a
   preview of exactly who will gain or lose access before saving.
8. **Evaluation**: a golden-set evaluator that measures retrieval quality (hit@5, MRR),
   staleness detection and permission violations.

---

## 3. Architecture

```
  People (Gradio UI)   Agents (MCP)   Programs (REST)        Operator (oc CLI)
          │                 │               │                       │
          └──── HTTP + identity ────────────┤                       │
                                     FastAPI REST API               │
                                            │                       │
                         ContextService  (the single core) ◄────────┘
              identity → principals · policy · validation · audit · answers
                 │              │               │              │
          HybridRetriever  DocumentReader   GraphReader    LLM provider
                 └──────────────┴───────┬───────┘
                        PostgreSQL 17 + pgvector (one database)
          documents · chunks (text, ACL, vector, tsvector) · graph · audit · feedback
                                        ▲
              IngestPipeline: Connector → Parser → Chunker → Embedder → Store
                                        ▲
              Folders (+ _acl.yaml)          PostgreSQL tables / views (read-only)
```

The code is organised in layers that talk through small Python `Protocol` interfaces, so
each part can be replaced without touching the others:

| Layer | Responsibility | Code |
|---|---|---|
| L1 Ingestion | Read sources, attach ACLs, parse, chunk, embed | `core/connectors`, `core/parsers`, `core/ingest`, `core/embeddings` |
| L2 Store | Persistence and schema migrations | `core/store` (7 SQL migrations) |
| L3 Retrieval | Hybrid search, document and graph reads, ACL-filtered in SQL | `core/retrieval`, `core/graph/reader.py` |
| L4 Service | Identity, policy, validation, audit, feedback, answers | `core/service.py` and friends |
| L5 Access | REST API, MCP, UI, CLI | `api/`, `mcp_server/`, `ui/`, `cli.py` |
| Knowledge | Ontology model, graph building, ontology authoring | `core/ontology*.py`, `core/graph/` |
| Operations | Change detection, evaluation, launcher | `core/ingest/watch.py`, `eval/`, `scripts/launcher.py` |

### Key design principles

- **One core, thin clients.** Every request goes through `ContextService`. The UI and the
  MCP server are plain HTTP clients of the API, so access logic exists in exactly one place.
- **One store.** Text, vectors, full-text index, ACLs, graph and audit log share one
  PostgreSQL database, so ranking, permission filtering and provenance happen in one query
  and one transaction.
- **Default deny.** A file no `_acl.yaml` covers, or a table with no ACL, is visible to nobody.
- **"Not found" equals "forbidden".** A caller cannot tell a forbidden id from a missing one.
- **Never send restricted content to a client**, not even to hide it in the UI; a test
  records UI network traffic to prove it.
- **Local first.** Embeddings and the default LLM run locally; nothing leaves the machine
  unless the admin explicitly switches to a cloud LLM.

---

## 4. Tools and technologies

| Area | Tool | Why I chose it |
|---|---|---|
| Language | Python 3.11+ | Best ecosystem for ML, parsing and LLM tooling |
| Environment | uv, hatchling | Fast, reproducible installs with a lock file |
| API | FastAPI, Uvicorn, Pydantic v2 | Typed request/response models enforce provenance on every result |
| Agent protocol | MCP Python SDK v2 | Standard way for agents to discover and call tools |
| UI | Gradio | Fast to build a capable UI, mounted on the same FastAPI app |
| Database | PostgreSQL 17 | One transactional store for everything |
| Vector search | pgvector (HNSW, cosine, iterative scan) | Vectors live next to the ACLs, so filtering happens in the same query |
| Keyword search | PostgreSQL `tsvector` + GIN | Exact terms (product codes, names) that embeddings miss |
| Fusion | Reciprocal Rank Fusion in SQL | Combines both rankings without score calibration |
| Parsing | Docling (IBM) | Structured text with pages and headings from PDF, DOCX and XLSX |
| Embeddings | sentence-transformers, `BAAI/bge-small-en-v1.5` | Strong small model that runs on a CPU |
| Local LLM | Ollama with Qwen2.5 7B | Private, free, good at cited answers |
| Cloud LLM (optional) | OpenAI `gpt-4.1-mini` | Faster answers when the admin allows it |
| Knowledge graph | Own ontology engine, RDFLib, TrustGraph (optional) | Typed, validated graph in Postgres; OWL/Turtle for standard tools |
| Database driver | psycopg 3, psycopg-pool | Read-only roles and read-only transactions for source databases |
| Testing | pytest | Unit, integration, API, MCP, UI, eval and permission-leak suites |
| Code quality | Ruff, mypy `--strict` | Lint, format and full static typing |
| Packaging | Docker, Docker Compose, PyInstaller | Container stack and a one-click Windows launcher |
| CI | GitHub Actions | Lint, type-check and tests against a pgvector service |

---

## 5. How I built it

I worked in small, verifiable vertical slices, each ending with passing tests and a commit:

| Phase | Work |
|---|---|
| **Core (slices 1 to 4)** | Ingestion pipeline (connector, parsers, chunker, embedder, pgvector store); hybrid search with citations, freshness and in-query ACL filtering; access policy and hidden-result counts; `ContextService` with audit and feedback behind FastAPI |
| **Access (slices 5 to 7)** | MCP server and Gradio UI as thin API clients; read-only PostgreSQL connector with per-table ACLs |
| **Quality and packaging (slices 8 to 9)** | Golden-set evaluation with permission-violation checks; Docker stack; local-only hardening (127.0.0.1 binding, Host-header allow-lists against DNS rebinding) |
| **Answers** | Cited answers from a local LLM fed only permitted passages; OpenAI as a second provider |
| **Knowledge graph** | YAML ontology, graph built at ingest, the "visible only if every source is visible" rule, API, MCP and UI access |
| **Ontology tooling** | Schema-driven drafts, LLM review, OWL/Turtle exchange, proposals from new documents, automatic add-only application with backups |
| **Operations** | `oc watch` change detection, skipping unchanged documents by fingerprint, an ingest status banner, a one-click launcher |
| **Admin console** | Upload data, change access with a gain/loss preview and optimistic version checks, switch the LLM at runtime |
| **Entity extraction** | LLM extraction of entities from documents, checked against the ontology and the source text; TrustGraph as an optional engine |

Every design choice is recorded with its reason in
[architecture/decisions.md](architecture/decisions.md) (63 decisions, D1 to D63).

---

## 6. Results

| Measure | Result |
|---|---|
| Automated tests | 590 collected, **587 passed**, 3 skipped (opt-in Docling tests) |
| Static checks | Ruff lint and format clean, mypy `--strict` clean |
| Retrieval quality | 37/37 golden cases pass, hit@5 27/27, MRR **0.948** |
| Security | **0 permission violations** in eval; leak suites for search, answers, graph, PostgreSQL and ACL changes all pass |
| Knowledge graph | Built live from sample data (entities, relations and cited mentions, 0 issues) |

---

## 7. Engineering challenges and how I solved them

| Challenge | Solution |
|---|---|
| Filtering after ranking leaks information and returns too few results | Put the ACL check inside the ranking SQL for both vector and full-text search, and use pgvector iterative scans so filtered queries still return `k` results |
| A graph fact can combine data from several documents with different ACLs | An entity or relation is shown only if the caller may read **every** source document; a mention only if they may read that passage |
| An LLM could leak restricted text | The model receives only the caller's permitted passages; answers that cite nothing are withheld; all passages used are returned for verification |
| Re-ingesting everything on every change is slow | Content fingerprints per document; unchanged documents are skipped, and the watcher waits for a change to be stable before ingesting |
| Changing folder access is risky | The admin console previews exactly which users gain or lose which files, checks the file version, and writes a backup before saving |
| Ontologies drift as new data arrives | Drafts from the schema, proposals from new documents, all validated; automatic application is add-only with backups |
| Proving that nothing leaks | Canary strings in restricted documents, leak suites across every channel, and a recorded-traffic test for the UI |

---

## 8. What I learned

- Security in RAG has to be enforced at the data layer; anything added later in the
  application or the prompt is too late.
- Provenance and freshness turn an LLM answer from a guess into something a user can verify.
- A single core with thin clients keeps behaviour identical across UI, API and agents.
- Evaluation sets that include **permission** cases, not just relevance cases, catch the
  failures that matter most in an enterprise setting.

---

## 9. Next steps

- Real authentication (OIDC / Keycloak) and MCP authorization
- Row-level database ACLs
- Reranking and a permission-aware answer cache
- Multi-hop graph traversal tools for agents
- Answer-quality metrics (Ragas) and tracing (OpenTelemetry / Langfuse)
