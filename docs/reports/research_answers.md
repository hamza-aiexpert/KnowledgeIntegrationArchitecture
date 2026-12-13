# Knowledge integration: research questions and answers

This document answers five research questions about Open Context. Section 6
lists the open-source tools used at each step. Each answer
separates two things:

- **Built:** what the project does today (Phase 1 plus LLM answers, the ontology/knowledge graph, automatic re-ingest, ontology drafting, document-based type proposals and OWL/Turtle exchange, a
  visible-ontology diagram and proposal button in the UI, spreadsheet ingestion, decisions D1-D56).
- **Proposed:** a design for what could come next. Nothing marked "proposed" exists in the code.

The project's quality bar applies to every proposal: permissions are checked
before any content leaves the store, every result keeps its provenance, and no
client receives content the caller may not see. Where a proposal could weaken
that bar, the risk is named next to it.

---

## 1. An architecture that integrates structured and unstructured data through integration layers

### Built

Open Context has five layers. Each layer has one job, and one interface
(`core/interfaces.py`) connects it to the next.

```
 L5  Access        MCP server · HTTP API · Gradio UI · CLI      (thin clients, no policy)
 L4  Service       ContextService: identity → principals, validation, audit, answer()
 L3  Retrieval     HybridRetriever: vector + full-text + RRF, ACL in the same SQL
 L2  Store         PostgreSQL 17 + pgvector: sources, documents, chunks, audit_log, feedback
 L1  Ingestion     Connector → Parser → Chunker → Embedder → PgStore
                   ├─ FolderConnector   (unstructured: PDF, DOCX, XLSX, Markdown, text)
                   └─ PostgresConnector (structured: tables and views)
```

**How the two kinds of data meet:** both are turned into the same unit, a
*document* split into *chunks*. Each chunk carries the same metadata:

| Field | Unstructured (folder) | Structured (Postgres) |
|---|---|---|
| Document | One file | One row (key columns form the id) |
| Text | Parsed by Docling or the text parser, chunked at 1,200 characters with 150 overlap | Only the listed columns, rendered as `column: value` lines |
| Title | File name (underscores become spaces) | Template, for example `Contract {contract_id} ({customer_name})` |
| ACL | Nearest `_acl.yaml` (`files:` entry overrides `default:`) | `acl:` per table in `config/open_context.yaml` |
| Modified date | File mtime | `modified_column` |
| Provenance | Path, page, heading | Schema, table, key values |

Because both sources end up in one `chunks` table with the same ACL and
freshness columns, one retrieval query serves both, and the permission check
is written once.

Integration rules that keep this safe:

- **Default deny:** a file or table with no ACL gets `acl = []` and matches nobody (for example `sales.leads`).
- **Column allow-list:** only listed columns are read, so sensitive columns such as `internal_risk_notes` never enter the index.
- **Read-only access:** the Postgres connector uses a SELECT-only role, and its DSN comes from an environment variable.
- **Fail closed:** if a source fails or its ACL cannot be read, that source is not updated. No content is published with a guessed ACL.

### Proposed: add a semantic layer

A third integration path would sit between L2 and L3: an **entity and relation
layer** (see section 2). It would not replace chunks. It would add typed
entities, such as `Customer`, `Contract`, `Product` and `Person`, with edges
between them. Each edge would point back to the chunks it came from.

```
 Structured rows ──► entities directly (keys and foreign keys are already relations)
 Documents ──────► chunks ──► entity/relation extraction (LLM or rules) ──► same entities
                                               │
                         every node and edge keeps: source chunk ids + ACL
```

Structured data gives the graph its reliable backbone, because keys and foreign
keys are exact. Documents add facts and context to that backbone.

---

## 2. Connecting an LLM Wiki, knowledge graphs, ontology graphs and MCP

The four pieces have different roles:

| Piece | Role | How it relates to Open Context |
|---|---|---|
| **Ontology graph** | The schema: which entity types and relations may exist (`Contract —belongs_to→ Customer`) | **Built (D47, D51, D52, D53):** `config/ontology.yaml` defines types with typed properties and enums, relations with domain, range and cardinality, and how tables map onto them. It is checked against the source config at load time. `oc ontology draft` proposes a candidate from the configured table schema, which a person reviews and merges; `--llm` lets local Ollama rename and describe existing entries from schema names only, and nothing applies it automatically. `oc ontology propose` (D54) goes further on new data: a local Ollama pass reads only chunks not yet proposed (tracked by content hash) and writes candidate types and relations to a git-ignored file, which is validated and never applied; `oc watch` can run it after a re-ingest when `graph.proposal.enabled` is set. `oc ontology export`/`import` exchange that vocabulary with TrustGraph or Protégé as OWL/Turtle (one-way for now); OWL cannot carry the row mappings, so they travel as annotations and the draft still decides what builds entities. |
| **Knowledge graph** | The instances: "Contract C-2026-001 belongs to Polder Foods" | **Built (D47, D48)** from tables (exact) plus label/alias mentions in passages. A local model can propose new *types* from passages (D54), but entity extraction from free text is not built. |
| **LLM Wiki** | Pages an LLM writes and keeps up to date by compiling raw sources into Markdown (Karpathy's pattern: ingest, query, lint) | Not built. It would hold summaries, one page per entity. |
| **MCP** | The protocol agents use to call tools | **Built:** `search`, `answer`, `get_document`, `submit_feedback`, `graph_schema`, `find_entities`, `get_entity` |

### Proposed connection design

```
                   ┌───────────── Ontology (types, relations, constraints) ─────────────┐
                   │ validates                                                          │
 Sources ─► Ingest ─► chunks (ACL, provenance) ─► Knowledge graph (entities, edges + ACL) │
                         │                               │                             │
                         └──────────► LLM Wiki pages (compiled per entity, ACL + sources)
                                                         │
                         ContextService (one permission check for all three)
                                                         │
                         MCP tools: search · answer · get_entity · neighbors · wiki_page
```

**Status:** steps 1 and 2 are built for structured rows (tables `graph_entities`,
`graph_relations`, `graph_mentions` in Postgres, rebuilt at ingest) together
with the `get_entity` and `find_entities` tools from step 4. Text extraction,
`neighbors` and the LLM Wiki are still proposals.

1. **The ontology comes first.** A small YAML or OWL/SHACL schema lists the entity types, their properties and the allowed relations. Structured tables map onto it directly (table → type, foreign key → relation). Text extraction is checked against it, so the LLM cannot invent new relation types.
2. **The knowledge graph sits beside chunks.** It is built from rows (exact) and from extraction over chunks (probabilistic, with a confidence score). Every node and edge stores the chunk ids it came from. It can live in Postgres too (an `entities` table and an `edges` table, or Apache AGE), which keeps one store and one transaction model.
3. **The LLM Wiki is a compiled view.** One page per important entity (a customer, a product, a policy) summarises what the sources say, with citations to chunk ids. A lint job finds stale or contradictory pages and rebuilds them when a source changes.
4. **MCP exposes all three as tools.** Examples: `get_entity(id)`, `neighbors(id, relation)`, `wiki_page(entity)`, beside the existing `search` and `answer`. Agents then choose: graph hops for relationship questions, wiki pages for overviews, and hybrid search for details.

### The permission rule that must not be skipped

Derived knowledge, such as an edge, a summary or a wiki page, can combine
content from several sources. The rule:

> A derived item may be shown only to callers who may read **every** source it
> was built from. Its ACL is the **intersection** of its sources' ACLs.

Example: a wiki page for Polder Foods built from the customer row (all-staff)
and the contract row (finance, executives) is visible only to finance and
executives. Engineering would see a separate page built only from what
engineering may read, or no page. Without this rule, a graph or wiki leaks by
summarising. The graph implements this rule (`oc_docs_visible` in SQL, D48)
and `tests/permissions/test_graph_leaks.py` checks it, including canary
strings and an entity built from sources with different ACLs. A wiki would
need the same tests before it ships.

---

## 3. Making all integrated knowledge accessible to AI agents for efficient retrieval

### Built

- **One gateway:** every agent request goes MCP → API → `ContextService`. There is one permission check, one audit row and one provenance format, whatever the client.
- **Hybrid retrieval in one SQL statement:** HNSW vector search and Postgres full-text search, fused with reciprocal rank fusion (k = 60, 50 candidates). The ACL is checked inside the query, and `hnsw.iterative_scan = strict_order` keeps filtered results from coming up short.
- **Agent-friendly results:** each hit returns text plus source, location, modified and ingested dates, and a STALE flag. The `answer` tool returns cited text and the cited passages, or a clear status (`no_answer`, `uncited`, `no_sources`).
- **Knowledge graph tools:** `find_entities`, `get_entity` and `graph_schema` give agents typed entities, relations with their sources, and cited mentions, filtered by the same intersection rule.
- **Hidden count:** agents learn that "3 results were hidden", but never which ones, so they can tell the user to ask someone with access.

### Proposed

- **A tool per kind of question:** `search` for details, graph traversal (`neighbors`, multi-hop) for relationships ("which contracts end this year for customers in region X"), wiki pages for overviews, and a safe structured query tool (parameterised and read-only, over allow-listed views) for counts and aggregates.
- **Tool descriptions that guide the agent:** state in each MCP tool description what the tool is good for, so the agent picks the cheapest tool that can answer.
- **Relevance cutoff:** return "no good match" instead of filling the list with weak hits (a known gap in the handover).
- **Real identity:** OIDC for the API and UI, and MCP authorization. Today the identity is a demo selector, which is safe only because everything is bound to 127.0.0.1.

---

## 4. Research: Glean context graphs, RAGFlow, OmniGraph and TrustGraph

| System | What it is | Main idea | What Open Context can take from it |
|---|---|---|---|
| **Glean (Enterprise Graph / context graphs)** | Commercial enterprise search and agent platform | A graph of people, projects, documents, tickets and systems, plus a *context graph* that adds the timeline of actions and events between them. It enables multi-hop reasoning and is offered to developers through APIs and MCP. Built inside each customer's single-tenant environment. | Permissions and activity signals are part of the graph, not an afterthought. Glean also says the result depends on connector quality, which matches our experience. |
| **RAGFlow** (InfiniFlow, open source) | RAG engine | *DeepDoc* parsing: OCR, layout and table structure recognition. Template-based chunking (paper, book, Q&A, table and others). Hybrid retrieval (vector + BM25) with reranking and citations. GraphRAG support. | Better parsing and chunk templates per document type. A reranker after our RRF step. We already have hybrid search and citations. |
| **OmniGraph** (ModernRelay, MIT) | Graph database for AI agents, stored on object storage (Lance format) | Git-style branches, commits, diffs and three-way merges for agent memory, so agents propose changes instead of overwriting shared knowledge. A typed schema (ontology), and graph, vector and full-text search in one query. | Typed ontology plus combined graph, vector and text queries. "Review before merge" fits an LLM Wiki where agents suggest page edits. |
| **TrustGraph** (open source, Apache 2.0) | Context or "agent intelligence" platform | Extracts entities and relations into a knowledge graph stored with vector embeddings, and retrieves through graph traversal plus vector search (GraphRAG). *Context cores* are versioned, portable bundles of graph edges and embeddings. The project says a core loads in about 1% of the time it took to build. | Build once, reuse many times: package an ingested and extracted knowledge set so it is not rebuilt for every environment. This cuts ingestion cost. |

**Note on "Omni":** a related academic idea, *Omni RAG* (the AkasicDB paper),
means retrieving jointly from vector, graph and relational data in one DBMS.
Open Context already does a two-way version of this: vector and full-text in
one Postgres query.

**Caution from the research:** a benchmark study found that graph-based RAG
does not always beat plain RAG. It helps mainly with multi-hop and hierarchical
questions, and graph indexing is expensive to build and to keep current. This
supports a staged approach: add the graph only for question types our golden
set shows we answer badly.

---

## 5. Creating and organising knowledge sources, and reducing retrieval and inference cost

### Organising sources (built)

- **One config file** (`config/open_context.yaml`) declares every source: its id, kind, path or DSN variable, tables, columns, titles, ACLs and `stale_after_days`.
- **ACL next to the data:** `_acl.yaml` files live in each folder, so the owners of a folder control access to it.
- **Freshness:** every chunk keeps its modified date. Results older than the source's `stale_after_days` are flagged STALE in the API, MCP and UI.
- **Feedback:** thumbs up or down per passage, stored with a snapshot hash so it survives re-ingest. It shows which sources need attention.

### Cost controls already in place

| Where | Control | Effect |
|---|---|---|
| Embedding | `bge-small-en-v1.5`, 384 dimensions, runs locally | No API cost; small index; fast HNSW |
| Retrieval | One SQL statement, ACL inside, 50 candidates per branch | No extra round trips; nothing to filter afterwards |
| LLM input | Only the top 6 permitted passages, capped at 12,000 characters | Bounded prompt size |
| LLM input (ontology review) | Schema names, PostgreSQL types, keys, foreign keys and sampled enums; no rows or documents | The review stays local and cannot invent columns |
| LLM calls | No hits: the LLM is not called (`no_sources`) | No spend on questions that cannot be answered |
| LLM output | `max_output_tokens` 600, temperature 0.1 | Bounded and predictable cost |
| Model choice | Local Ollama only in this setup; the OpenAI provider exists but is not configured | Zero marginal cost locally, nothing leaves the machine |

### Proposed cost reductions

1. **Incremental ingestion:** skip documents whose `content_hash` has not changed. Today every run re-parses and re-embeds everything, so cost grows with the corpus.
2. **Compile once, read many** (LLM Wiki and TrustGraph context cores): summarise frequently asked entities once, and answer overview questions from a single short page instead of six raw passages.
3. **Retrieval cascade:** answer from the cheapest layer that is enough. Structured query, then wiki page, then hybrid search, then the LLM. Many factual questions (a contract end date, a product status) need no LLM at all.
4. **Relevance cutoff and a reranker:** send fewer, better passages, so prompts are smaller and answers better.
5. **Model routing:** a small local model (for example `qwen2.5:1.5b`) for simple lookups, and a larger one only for multi-passage synthesis.
6. **Caching, done safely:** cache answers and embeddings, but the cache key must include the caller's *principal set* and the source versions. A cache keyed only on the question would serve one user's answer to another user. That would be a permission leak, so this must be tested like the other leak tests.
7. **Prompt caching:** keep the system prompt fixed and first in the request, so providers that cache prompt prefixes can reuse it.

---

## 6. Open-source tools at each step

### Built: what the project uses today

Versions and the dependency list are in `pyproject.toml`.

| Step | Tool | What it does here | License |
|---|---|---|---|
| **Ingest: read files** | Python standard library (`pathlib`) + PyYAML | Walks folders and reads `_acl.yaml` and the config | PSF / MIT |
| **Ingest: read tables** | psycopg 3 + psycopg-pool | Read-only connection to the source database | LGPL-3.0 |
| **Ingest: parse** | Docling (IBM) | PDF and DOCX into structured text with pages and headings (OCR off) | MIT |
| **Ingest: chunk** | Own code (`ingest/chunker.py`) | 1,200-character chunks with 150 overlap and heading context | — |
| **Ingest: embed** | sentence-transformers + PyTorch | Runs the embedding model on the CPU | Apache 2.0 / BSD-3 |
| **Embedding model** | BAAI `bge-small-en-v1.5` | 384-dimensional embeddings | MIT |
| **Store** | PostgreSQL 17 | Documents, chunks, audit log, feedback; full-text search (`tsvector`, GIN) | PostgreSQL License |
| **Vector index** | pgvector | `vector(384)` column, HNSW index, cosine distance, iterative scan | PostgreSQL License |
| **Retrieval** | SQL in PostgreSQL | Vector + full-text search, RRF fusion and the ACL check in one statement | — |
| **Validation and models** | Pydantic v2 | Config, requests, responses and typed results | MIT |
| **Ontology and knowledge graph** | Own code (`core/ontology.py`, `core/ontology_draft.py`, `core/ontology_owl.py`, `core/graph/`) + PyYAML + PostgreSQL tables; optional `rdflib` for OWL import | YAML ontology checked with Pydantic; a candidate can be drafted from the source schema, optionally reviewed by local Ollama; exported/imported as OWL/Turtle for TrustGraph or Protégé; graph stored in Postgres and filtered in SQL | - |
| **HTTP API** | FastAPI + Uvicorn | `/v1/search`, `/v1/answer`, documents, feedback, audit | MIT / BSD-3 |
| **Agent access** | MCP Python SDK | MCP server over stdio or streamable HTTP | MIT |
| **HTTP client** | httpx | The MCP server and UI call the API | BSD-3 |
| **User interface** | Gradio | Search, Answer with LLM, document view, feedback (mounted on FastAPI) | Apache 2.0 |
| **LLM runtime (local)** | Ollama | Serves the local model over `/api/chat` | MIT |
| **LLM model (local)** | Qwen2.5 (`7b` default, `1.5b` on slow machines) | Writes cited answers from permitted passages; optionally names/describes an ontology draft from schema metadata | Apache 2.0 |
| **LLM (alternative, not configured)** | OpenAI API (`gpt-4.1-mini`) | Second provider kept in the code for a later phase. **Not open source**; if selected, permitted passages would leave the machine. Not configured here. | Proprietary |
| **Containers** | Docker Engine / Compose, image `pgvector/pgvector:pg17` | Database and app images | Apache 2.0 |
| **Packaging** | uv, hatchling | Environments, lock file, build | MIT, Apache 2.0 / MIT |
| **Testing** | pytest | Unit, integration, permission, API, MCP, UI and eval tests | MIT |
| **Code quality** | Ruff, mypy (`--strict`) | Lint, format and type checks | MIT |
| **Sample data** | fpdf2, python-docx | Generate the sample PDF and DOCX files | LGPL-3.0, MIT |
| **Evaluation** | Own code (`oc eval`) | Golden set: hit@5, MRR and permission violations | — |

Docker Desktop, used to run Docker on Windows, is not open source. The engine
and Compose it runs are.

### Proposed: tools for the next steps

These tools are candidates. None of them is installed or tested in this
project, so each would need its own evaluation and license check before use.

| Step | Open-source options | Why |
|---|---|---|
| **Ontology (richer than the YAML one)** | Protégé (editor), RDFLib, pySHACL, LinkML | Define entity types and relations; check extracted facts against SHACL shapes |
| **Knowledge graph store** | Apache AGE (graph extension for PostgreSQL), Neo4j Community, OmniGraph | AGE keeps one database and one transaction model; Neo4j has the largest ecosystem; OmniGraph adds branches and merges |
| **Entity and relation extraction** | spaCy, GLiNER, Microsoft GraphRAG, LightRAG | Rules and small models for cheap extraction; LLM-based graph building where needed |
| **GraphRAG platforms (reference designs)** | TrustGraph, RAGFlow | Compare our design with complete open-source systems |
| **LLM Wiki** | Markdown files in git, built with MkDocs | Pages as plain files with history and review; a lint job checks staleness and broken links |
| **Better parsing and OCR** | Docling with OCR on (EasyOCR or Tesseract), Unstructured | Scanned PDFs (currently they yield no text) |
| **Reranking** | `bge-reranker-v2-m3` through sentence-transformers | Re-score the top RRF candidates and send fewer passages to the LLM |
| **Incremental ingestion** | Own hash check per document; Debezium (change data capture) for databases | Re-process only the documents that changed. `oc watch` (built, D50) already finds *which source* changed by polling, then re-ingests that source in full. |
| **Caching** | Valkey, or a Postgres table | Answer and embedding cache. The key must include the caller's principal set and the source versions. |
| **LLM serving and routing** | vLLM, llama.cpp, LiteLLM | Faster local serving; send simple questions to small models |
| **Authentication** | Keycloak (OIDC), Authlib | Replace the demo identity with real login and MCP authorization |
| **Answer-quality evaluation** | Ragas | Faithfulness and citation-correctness metrics next to `oc eval` |
| **Tracing and cost tracking** | OpenTelemetry, Langfuse | Tokens, latency and cost for each request. Traces must not store passage text that the audit log does not already allow. |

---

## Summary

Open Context already integrates structured and unstructured data into one
permission-aware, provenance-carrying index, and makes it available to agents
through MCP. The research points to three extensions:

1. An ontology-checked knowledge graph built mainly from structured keys (first version built: D47–D49).
2. A compiled LLM Wiki for overviews.
3. A retrieval cascade with safe caching to cut cost.

All three need the same rule: derived knowledge inherits the **intersection**
of its sources' ACLs, and is covered by the leak tests before it ships.

## Sources

- Glean: [Enterprise Graph](https://www.glean.com/enterprise-context/enterprise-graph), [How knowledge graphs work](https://glean.com/blog/knowledge-graph-agentic-engine), [Context is the next data platform](https://www.glean.com/blog/context-data-platform), [How do you build a context graph?](https://www.glean.com/blog/how-do-you-build-a-context-graph), [Glean Live fall 2025](https://glean.com/blog/live-fall-25-main)
- RAGFlow: [DataCamp tutorial](https://www.datacamp.com/tutorial/ragflow), [README (mirror)](https://huggingface.co/spaces/retopara/ragflow/raw/9cded992f6e980bb02d98f93afb13a80a93d6f3f/README.md)
- OmniGraph: [GitHub: ModernRelay/omnigraph](https://github.com/modernrelay/omnigraph), [omnigraph.dev](https://www.omnigraph.dev/), [Lakehouse graph engine write-up](https://neelshah18.com/blog/omnigraph-lakehouse-graph-engine-ai-agents/)
- TrustGraph: [GitHub: trustgraph-ai/trustgraph](https://github.com/trustgraph-ai/trustgraph), [Introduction to TrustGraph](https://docs.trustgraph.ai/overview/introduction), [Atlan overview](https://atlan.com/know/ai-agent/knowledge-graph/what-is-trustgraph-used-for-in-ai-pipelines/)
- LLM Wiki: [Karpathy's gist](https://gist.github.com/karpathy/442a6bf555914893e9891c11519de94f), [LLM Wiki explained](https://www.taskade.com/blog/llm-wiki-explained.md)
- Graph RAG research: [AkasicDB / Omni RAG](https://arxiv.org/pdf/2608.09214), [When to use graphs in RAG](https://arxiv.org/pdf/2506.05690), [Graph-based RAG survey](https://arxiv.org/pdf/2504.10499)

Vendor claims (Glean, TrustGraph, OmniGraph) come from their own pages and were
not independently verified.
