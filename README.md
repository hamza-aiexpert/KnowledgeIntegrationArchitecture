<div align="center">

# Open Context

### A permission-aware knowledge integration layer for AI agents

Unifies company documents and databases into one searchable index and knowledge graph,
and serves it to AI agents (**MCP**), programs (**REST API**) and people (**web UI**),
so that every user, and every agent acting for them, sees **only what they are allowed to see**.

![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-API-009688?logo=fastapi&logoColor=white)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL_17-pgvector-4169E1?logo=postgresql&logoColor=white)
![MCP](https://img.shields.io/badge/MCP-agent_tools-6E56CF)
![Gradio](https://img.shields.io/badge/Gradio-UI-F97316)
![Docker](https://img.shields.io/badge/Docker-Compose-2496ED?logo=docker&logoColor=white)
![Tests](https://img.shields.io/badge/tests-587_passed-2EA44F)
![mypy](https://img.shields.io/badge/mypy-strict-1F5082)
![License](https://img.shields.io/badge/license-Apache_2.0-blue)

[Overview](#overview) ·
[Architecture](#architecture) ·
[Tech stack](#tech-stack) ·
[Quickstart](#quickstart) ·
[Project structure](#project-structure) ·
[Documentation](#documentation) ·
[Author](#author)

</div>

---

## Overview

Companies keep knowledge in two kinds of places: **unstructured** files (policies,
runbooks, PDFs, Word and Excel files) and **structured** databases (products,
customers, contracts). AI agents need both, but an agent must never reveal something
the person it works for is not allowed to read.

**Open Context** is the layer between the data and the agents. It:

1. **Integrates** documents and database tables into one hybrid (vector + full-text) index.
2. **Keeps provenance** for every passage and graph fact: source, location, modified date, freshness.
3. **Enforces access control inside the SQL query itself**, so restricted content never
   reaches application code, the API, MCP or the UI.
4. **Builds a knowledge graph** shaped by an ontology, filtered by the same permissions.
5. **Serves it** to agents over MCP, to programs over a REST API, and to people through a web UI.
6. **Answers questions with citations** using a local LLM that only sees the caller's permitted passages.

> The same question returns different results for different users, and a
> forbidden document is indistinguishable from one that does not exist.

### Highlights

| | |
|---|---|
| 🔐 **Permission-aware retrieval** | Per-document and per-table ACLs, default deny, filtered in SQL; dedicated leak-test suites with canary strings |
| 🔎 **Hybrid search** | pgvector HNSW + PostgreSQL full-text, fused with Reciprocal Rank Fusion in a single statement |
| 🧠 **Knowledge graph and ontology** | YAML ontology, entities/relations from tables and documents, OWL/Turtle exchange with TrustGraph and Protégé |
| 🤖 **Agent-ready (MCP)** | `search`, `answer`, `get_document`, `find_entities`, `get_entity`, `graph_schema`, `submit_feedback` |
| 💬 **Cited LLM answers** | Local Ollama (Qwen2.5) or OpenAI; answers without a citation are withheld |
| 🔄 **Live re-ingestion** | `oc watch` detects changed files, rows, ACLs and config; unchanged documents are skipped |
| 🧾 **Audit and feedback** | Every call is audited (channel, query, returned and hidden counts); 👍/👎 feedback per result |
| 🛠️ **Admin console** | Upload data, change folder access with a "who gains / loses access" preview, switch the LLM |
| 📊 **Evaluation** | Golden-set eval: 37/37 cases, hit@5 27/27, MRR 0.948, **0 permission violations** |

---

## Architecture

```mermaid
flowchart TB
    subgraph Clients
        UI["Gradio Web UI<br/>:7860"]
        MCP["MCP Server<br/>:8001/mcp"]
        PRG["Programs / curl"]
        CLI["oc CLI<br/>ingest · watch · graph · ontology · eval"]
    end

    UI -->|HTTP + identity| API
    MCP -->|HTTP + identity| API
    PRG --> API
    API["FastAPI REST API<br/>:8000 · validation · Host check"]

    API --> SVC
    CLI --> SVC
    SVC["ContextService (single core)<br/>identity → principals · policy · audit · feedback · answer"]

    SVC --> RET["Hybrid Retriever<br/>vector + full-text + RRF"]
    SVC --> DOC["Document Reader"]
    SVC --> GR["Graph Reader"]
    SVC --> LLM["LLM Provider<br/>Ollama (local) / OpenAI"]

    RET --> DB
    DOC --> DB
    GR --> DB
    DB[("PostgreSQL 17 + pgvector<br/>documents · chunks (text, ACL, vector, tsvector)<br/>graph · audit_log · feedback · ingest_state")]

    subgraph Ingestion
        SRC1["Folders<br/>md · txt · html · pdf · docx · xlsx<br/>+ _acl.yaml"]
        SRC2["PostgreSQL tables / views<br/>read-only snapshot"]
        PIPE["Connector → Parser (Docling) → Chunker<br/>→ Embedder (bge-small) → Store"]
        GB["Graph Builder<br/>ontology.yaml + rows + LLM extraction"]
    end

    SRC1 --> PIPE
    SRC2 --> PIPE
    PIPE --> DB
    DB --> GB --> DB
```

**Two principles hold the design together**

- **One core.** Every request, from any client, goes through `ContextService`. The UI and
  the MCP server are thin HTTP clients and contain no access logic, so there is exactly one
  place where permissions are decided.
- **One store.** Passages, vectors, the full-text index, ACLs, the graph, the audit log and
  ingest state live in one PostgreSQL database, so a single SQL statement can rank,
  filter by ACL and return provenance together.

**Security rules enforced in code and tests:** never bypass the ACL filter · never return
content without provenance · never send restricted content to any client (not even to hide
it in the UI) · never log secrets · default deny · "not found" equals "forbidden".

Full details: **[docs/architecture/ARCHITECTURE.md](docs/architecture/ARCHITECTURE.md)**.

---

## Tech stack

| Layer | Tools |
|---|---|
| **Language and tooling** | Python 3.11+, uv, hatchling, Ruff, mypy (`--strict`), pytest |
| **API** | FastAPI, Uvicorn, Pydantic v2 |
| **Agent access** | Model Context Protocol (official Python SDK v2), stdio and streamable HTTP |
| **Web UI** | Gradio (mounted on FastAPI) |
| **Storage and search** | PostgreSQL 17, pgvector (HNSW, cosine), `tsvector` + GIN full-text, RRF fusion |
| **Document parsing** | Docling (PDF, DOCX, XLSX), own Markdown/text/HTML parsers |
| **Embeddings** | sentence-transformers + PyTorch (CPU), `BAAI/bge-small-en-v1.5` (384-d) |
| **LLM** | Ollama with Qwen2.5 (local, default), OpenAI `gpt-4.1-mini` (optional) |
| **Knowledge graph** | Own ontology engine, OWL/Turtle via RDFLib, optional TrustGraph (Cassandra, Qdrant, Pulsar) extraction engine |
| **Database access** | psycopg 3, psycopg-pool (read-only roles and transactions) |
| **Packaging and ops** | Docker, Docker Compose, PyInstaller Windows launcher, GitHub Actions CI |

---

## Quickstart

### Option A: Docker

```bash
docker compose up -d --build      # db, setup, api, mcp, ui
docker compose run --rm ingest    # ingest the sample documents and database
```

| Service | URL |
|---|---|
| Web UI | http://localhost:7860 |
| REST API (OpenAPI docs) | http://localhost:8000/docs |
| MCP (streamable HTTP) | http://localhost:8001/mcp |

### Option B: uv (verified path)

Needs Python 3.12, [uv](https://docs.astral.sh/uv/) and PostgreSQL 17 with pgvector
(easiest: `docker compose up -d db`, on `127.0.0.1:5433`).

```bash
uv sync --extra ml                                        # app + Docling + sentence-transformers
cp .env.example .env                                      # database URLs
uv run python scripts/prepare_sample_data.py              # sample PDF/DOCX, file dates
uv run --env-file .env python scripts/seed_sample_db.py   # sample ops DB + read-only role
uv run --env-file .env oc ingest                          # index everything

uv run --env-file .env oc api                             # http://127.0.0.1:8000
uv run oc mcp --transport streamable-http                 # http://127.0.0.1:8001/mcp
uv run --env-file .env oc ui                              # http://127.0.0.1:7860
uv run --env-file .env oc watch                           # re-ingest on changes
```

Optional local LLM answers: `ollama pull qwen2.5:7b`.

### Try the permission model

The sample data is a fictional company, **Halcyon Robotics**, with demo users:

| User | Groups | Sees, for example |
|---|---|---|
| `alice` | engineering | runbooks, architecture, the postmortem |
| `bob` | hr | salary bands, HR investigations |
| `carol` | finance, executives | budget, financials, acquisition plan, contracts |
| `dave` | contractors | public docs and the product catalog only |

Search `salary band for a Staff Engineer` as **alice**: no results, and a
**🔒 N results hidden** count. Switch to **bob**: the salary bands appear, with citation
and freshness.

```bash
curl -s http://localhost:8000/v1/search \
  -H "X-OC-User: dave" -H "Content-Type: application/json" \
  -d '{"query": "Is the Kestrel K1 still sold?", "k": 3}'
```

### Connect an AI agent

```bash
claude mcp add --transport http open-context http://localhost:8001/mcp
```

Then ask: *"As carol, when does the Polder Foods contract end? Cite the source."*

> **Note:** the identity is a demo identity (`X-OC-User` header / MCP `caller`), not real
> authentication, so every service binds to `127.0.0.1`. Real authentication (OIDC) is on the roadmap.

The complete guide (UI tour, admin tabs, ontology tools, configuration, troubleshooting) is in
**[docs/guides/USER_GUIDE.md](docs/guides/USER_GUIDE.md)**.

---

## Project structure

```
.
├── src/open_context/            # Application package
│   ├── core/                    # The one core: everything with business rules
│   │   ├── connectors/          #   folder and PostgreSQL source connectors
│   │   ├── parsers/             #   Docling and plain-text parsers
│   │   ├── ingest/              #   pipeline, chunker, fingerprints, watcher, activity
│   │   ├── embeddings/          #   sentence-transformers / fake embedder
│   │   ├── store/               #   PgStore + SQL migrations (001–007)
│   │   ├── retrieval/           #   hybrid search, document and source readers
│   │   ├── graph/               #   graph builder, reader, LLM / TrustGraph extraction
│   │   ├── ontology*.py         #   ontology model, drafting, proposals, OWL exchange
│   │   ├── service.py           #   ContextService: identity, policy, audit, answers
│   │   └── policy.py, identity.py, audit.py, feedback.py, llm.py, ...
│   ├── api/                     # FastAPI app (thin layer over ContextService)
│   ├── mcp_server/              # MCP server (thin client of the API)
│   ├── ui/                      # Gradio UI and admin tabs (thin client of the API)
│   ├── eval/                    # Golden-set evaluation (oc eval)
│   └── cli.py                   # `oc` command-line entry point
├── tests/                       # 590 tests
│   ├── unit/  integration/  api/  mcp/  ui/  eval/
│   └── permissions/             #   leak suites: search, answers, graph, Postgres, ACL changes
├── config/                      # open_context.yaml, ontology.yaml
├── sample_data/                 # Demo company: users, documents + _acl.yaml, DB seed
├── eval/                        # Golden question sets
├── scripts/                     # Sample data, DB seed, model warm-up, launcher, smoke tests
├── deploy/trustgraph/           # Optional TrustGraph deployment
├── docs/                        # Documentation (see below)
│   ├── architecture/            #   architecture and 63 design decisions
│   ├── guides/                  #   user guide, sample data, ontology exchange
│   ├── reports/                 #   handover, eval results, research answers
│   ├── presentations/           #   developer and student decks
│   └── assets/                  #   UI walkthrough video
├── .github/workflows/ci.yml     # Lint, format, type-check, tests
├── Dockerfile, docker-compose.yml
└── pyproject.toml, uv.lock
```

---

## Quality and testing

| Check | Result |
|---|---|
| Test suite | 590 collected: **587 passed**, 3 skipped (opt-in Docling tests) |
| Lint / format | `ruff check`, `ruff format --check`: clean |
| Types | `mypy --strict`: clean |
| Retrieval eval (real model) | 37/37 cases, hit@5 27/27, MRR **0.948** |
| Permission violations | **0** |

```bash
docker compose up -d db
uv run --env-file .env pytest
uv run ruff check . && uv run ruff format --check .
uv run mypy
uv run --env-file .env oc eval
```

---

## Documentation

| Document | Contents |
|---|---|
| **[Project overview](docs/PROJECT_OVERVIEW.md)** | What I built, why, the tools used and the key engineering decisions |
| **[Architecture](docs/architecture/ARCHITECTURE.md)** | Layers, data flows, permission model, data model |
| [Design decisions](docs/architecture/decisions.md) | Every decision with its reason (D1–D63) |
| **[User guide](docs/guides/USER_GUIDE.md)** | Running, using the UI, adding data, permissions, ontology tools, MCP, API |
| [Sample data](docs/guides/sample_data.md) | The demo company, its users, documents and tables |
| [Ontology exchange](docs/guides/ontology-exchange.md) | OWL export/import with TrustGraph and Protégé |
| [Handover report](docs/reports/HANDOVER.md) | Status, what is built and verified, limits, next steps |
| [Eval results](docs/reports/eval_results.md) | Latest evaluation run |
| [Research answers](docs/reports/research_answers.md) | Research questions, open-source tools, proposed designs |

A UI walkthrough video is in [docs/assets/walkthrough.mp4](docs/assets/walkthrough.mp4).

---

## Roadmap

- Real authentication (OIDC / Keycloak) and MCP authorization
- Row-level database ACLs
- Reranking (`bge-reranker`) and permission-aware answer caching
- Multi-hop graph traversal tools for agents
- Answer-quality metrics (Ragas) and tracing (OpenTelemetry / Langfuse)

---

## Author

**Syed Muhammad Hamza** · AI Engineer
📧 [m.hamza.aiexpert@gmail.com](mailto:m.hamza.aiexpert@gmail.com) ·
🐙 [github.com/hamza-aiexpert](https://github.com/hamza-aiexpert)

Designed and built end to end: architecture, backend, retrieval, security model,
knowledge graph, agent integration, UI, tests and documentation.

## License

Released under the [Apache License 2.0](LICENSE).
