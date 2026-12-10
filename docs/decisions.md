# Decision log

Format: **Decision**, then alternatives considered and the reason.

## D1. Single PostgreSQL + pgvector store (Phase 1)
- **Decision:** chunks, embeddings, metadata, ACLs, audit and feedback all live in one Postgres 17 + pgvector database (image `pgvector/pgvector:pg17`, pgvector 0.8.x verified in a container).
- **Alternatives:** dedicated vector DB (Qdrant, Weaviate) + separate metadata DB; OpenSearch for hybrid search.
- **Reason:** one transaction covers document, chunks and ACL, so an ACL change can never be half-applied. Fewer moving parts. Hybrid search is possible in one SQL query.

## D2. ACL and freshness denormalised onto every chunk
- **Decision:** `chunks.acl text[]`, `source_modified_at` and `ingested_at` are copied from the document onto each chunk, with a GIN index on `acl`.
- **Alternatives:** join to `documents` at query time; row-level security policies.
- **Reason:** the retrieval query filters on ACL in the same WHERE clause that ranks candidates, with no join to forget. Postgres RLS remains a possible extra layer in a later phase.

## D3. Default deny, principals as `user:<id>` / `group:<id>`
- **Decision:** a document with no covering `_acl.yaml` gets an empty ACL and is visible to nobody. Principal strings are validated by a strict regex at every boundary (models, manifests, identity directory).
- **Alternatives:** default-allow to an "all-staff" group; free-form group names.
- **Reason:** a forgotten manifest must fail closed. A strict format prevents look-alike principals (`Group:HR`, `hr`) silently not matching.

## D4. Groups resolved server-side from a demo directory
- **Decision:** callers pass only a user id; `IdentityDirectory` (from `sample_data/users.yaml`) resolves groups.
- **Alternatives:** callers send their groups; JWT claims.
- **Reason:** a client must never be able to grant itself a group. This is still not authentication (any caller can name any user), which is explicitly out of scope for Phase 1 and labelled as such in the UI.

## D5. Full-snapshot re-ingest that fails closed
- **Decision:** each ingest run rewrites every document of a source atomically (document and chunks deleted and re-inserted in one transaction), removes documents that disappeared, and also removes a document whose re-ingest failed.
- **Alternatives:** keep the previous version of a document that failed to parse (fail open); skip unchanged documents (incremental).
- **Reason:** keeping an old version could keep an old, looser ACL, which is a permission leak. Incremental processing is Phase 2 scope. If the connector itself fails (for example a malformed `_acl.yaml`), the run aborts before removing or marking anything, and the error is surfaced.

## D6. Folder connector ACLs via `_acl.yaml` manifests
- **Decision:** nearest manifest up the folder tree wins; `files:` entries override `default:` only for files in that manifest's own folder.
- **Alternatives:** filesystem ACLs (not portable across Windows/Linux/containers); one global manifest.
- **Reason:** portable, reviewable in Git, and mirrors how shared drives scope access by folder.

## D7. Docling for PDF/DOCX with OCR disabled; plain parsers for md/txt/html
- **Decision:** `DoclingParser` (Docling 2.x, `DocumentConverter` + `PdfPipelineOptions(do_ocr=False)`, APIs checked against the installed 2.156) groups items by (page, heading path). Markdown/text/HTML use dependency-free parsers.
- **Alternatives:** Unstructured; pypdf + python-docx.
- **Reason:** Docling gives page numbers and heading structure for citations. OCR is off because Phase 1 targets born-digital PDFs and OCR adds a large model download. Scanned PDFs therefore produce no text (known limitation).
- **Note:** Docling downloads its layout and table models (~500 MB) from Hugging Face on first use. On slow networks this took tens of minutes; the Docker image will pre-download them at build time.

## D8. Heavy ML dependencies are an optional extra
- **Decision:** `docling` and `sentence-transformers` live in the `ml` extra and are imported lazily. Unit and integration tests use a deterministic `FakeEmbedder` and text-only sample files.
- **Alternatives:** always install everything.
- **Reason:** keeps CI and lint/type-check fast. Real-model tests run with `OC_RUN_ML=1`.

## D9. Embedding model `BAAI/bge-small-en-v1.5` (384-d), pinned in the store
- **Decision:** default local model via sentence-transformers. The store records model id and dimension in `oc_meta` and refuses to start with a different one.
- **Alternatives:** `all-MiniLM-L6-v2`; Ollama embeddings.
- **Reason:** small, CPU-friendly, strong retrieval quality for its size. Mixing vectors from two models silently ruins search, so a mismatch is a hard error.

## D10. Character-based, section-bounded chunking
- **Decision:** chunks never cross a section boundary (so each keeps one precise location); max 1200 chars with ~150 chars overlap. The title and heading path are stored separately as `context` and indexed with the text, but not shown as the snippet.
- **Alternatives:** token-based chunking; semantic chunking.
- **Reason:** simplest approach that keeps citations exact. Token-aware chunking can replace it behind the same function.

## D11. Logical source URIs
- **Decision:** folder documents get URIs like `file://company-docs/hr/salary_bands_2026.md` (source id + relative path), not absolute host paths.
- **Reason:** stable across machines and containers, and doesn't leak host filesystem layout to clients.

## D12. Hybrid retrieval in one SQL statement with reciprocal-rank fusion
- **Decision:** vector candidates (pgvector cosine, HNSW) and keyword candidates (Postgres full-text, `ts_rank_cd`) are each limited to 50, then fused with RRF (`1/(60 + rank)`), all in one query. Keyword matching uses OR over the stemmed query terms.
- **Alternatives:** BM25 via an extension (ParadeDB `pg_search`) or OpenSearch; weighted score blending; AND semantics (`websearch_to_tsquery`).
- **Reason:** RRF needs no score normalisation across two very different scorers. One statement means the ACL predicate sits in both candidate lists and cannot be skipped. AND semantics almost never match natural-language questions. Native BM25 can be evaluated later behind the `Retriever` interface if the eval shows keyword ranking is the weak spot.

## D13. ACL filter placement and filtered-vector recall
- **Decision:** the ACL predicate (`chunks.acl && caller_principals`) is in the WHERE clause of both candidate lists and again on the final join. Every query sets `hnsw.iterative_scan = strict_order` (pgvector ≥ 0.8) and `hnsw.ef_search = 100` for its own transaction only.
- **Alternatives:** filter results in Python after retrieval (rejected: content would reach application memory and recall would collapse); partial HNSW index per group (doesn't scale with group count).
- **Reason:** permission filtering happens inside retrieval, never after. Without iterative scan, a caller who can see little would get few or no vector results, because HNSW returns ~ef_search neighbours before filtering. For selective ACLs the planner already uses the ACL GIN index and does an exact search. A test forces the HNSW path and fails (0 of 5 results) if iterative scan is turned off.
- **Limit:** `hnsw.max_scan_tuples` (default 20,000) caps how far an iterative scan goes, so for very large corpora with very selective ACLs the vector list can still come back short. The keyword list and GIN path are unaffected. This is a recall limit, never a leak.

## D14. Staleness is computed at query time
- **Decision:** `is_stale = age_days > stale_after_days`, where age is measured from `source_modified_at` and the threshold is per source (default 180, sample docs 365). Results always also carry `ingested_at`.
- **Reason:** staleness changes with the clock, not with the data, so storing it would itself go stale.

## D15. "Hidden by access rules" count: integer only, computed in SQL, configurable
- **Decision:** a second statement ranks the same query with the ACL filter removed, takes the top-k, and returns only `count(*)` of rows whose ACL the caller doesn't hold. On by default (`retrieval.report_hidden_count`).
- **Alternatives:** count all non-permitted matches (bigger number, a stronger existence signal); compute in Python from unfiltered results (rejected: restricted content would enter application memory).
- **Reason:** the spec asks for this count. No id, title, snippet or score of a hidden item ever leaves the database, which the leak suite checks on the serialised payload.
- **Known side channel:** a caller can learn that restricted content matching a query exists (e.g. probing "Project Falcon" shows "3 hidden"). This is inherent to showing a count, and is why it can be turned off.

## D16. `get_document`: "not found" and "forbidden" are indistinguishable
- **Decision:** returns `None` for both a missing id and a forbidden one. The document row and every chunk are filtered on ACL in SQL.
- **Reason:** a different answer for forbidden documents would let callers probe which document ids exist.

## D17. Leak suite ground truth and mutation checks
- **Decision:** `tests/permissions` uses a hand-written user x document visibility matrix (read off the manifests, not computed by the connector), unique canary strings in restricted documents, every user x 16 probes on search, every user x document on `get_document`, an independent oracle for the hidden count, and five ACL-change scenarios (tighten, loosen, move into a restricted folder, delete a manifest, server-side groups).
- **Evidence the suite bites:** removing the search ACL filter fails 69 tests; removing the document-level ACL from `get_document` fails all 5 of its tests. Removing only the redundant final re-check changes nothing observable, as designed.

## D18. One `ContextService` facade; every call audited, fail closed
- **Decision:** `core/service.py` owns identity resolution, policy, validation, retrieval, feedback and auditing. The FastAPI app (and later MCP, UI and CLI) only translate requests and map exceptions to status codes. Every call writes an audit row (user, resolved principals, action, client channel, query, target, returned ids, hidden count, status, duration), including unknown users, invalid input, not-found and errors. If the audit row can't be written, the call fails and returns nothing.
- **Alternatives:** audit in HTTP middleware (would miss MCP/CLI and couldn't see returned ids); best-effort async audit (could silently drop records).
- **Reason:** one source of truth for logic; an access that isn't recorded isn't allowed.

## D19. Demo identity over HTTP: `X-OC-User` header, groups never accepted from clients
- **Decision:** the API reads only a user id from `X-OC-User`; groups come from the server-side directory. Unknown users get 401 with a generic message. `X-OC-Client` is recorded in the audit log as information only, and is never used for access decisions.
- **Reason:** keeps the trust boundary in the core. Real authentication (SSO/OAuth) replaces only how the user id is established; nothing downstream changes.

## D20. Feedback targets must be visible to the caller; snapshot instead of foreign key
- **Decision:** feedback is inserted by `INSERT ... SELECT FROM chunks WHERE id = ? AND acl && principals`, so a forbidden or missing chunk gives the same 404 and nothing is stored. Rows keep chunk id, document id, source id and chunk hash, with no foreign key.
- **Reason:** feedback can't be used to probe for restricted chunk ids, and it survives re-ingest (chunks are rewritten each run) for the Phase 3 curation queue.

## D21. Sources view counts only documents the caller may read
- **Decision:** `GET /v1/sources` lists every configured source, but document counts, stale counts and the newest-modified time cover only documents visible to the caller.
- **Known exposure:** source names and descriptions are visible to every demo user. They are admin configuration, not content. If a source name is itself sensitive, a later phase can hide sources with zero visible documents.

## D22. Connection pooling
- **Decision:** `psycopg_pool.ConnectionPool` (verified psycopg-pool 3.3 API) shared by all query components through a small `Database` wrapper. Ingest and migrations keep direct connections.
- **Reason:** the API is long-running; one pool per process is the simplest correct setup.

## D23. MCP server on the official SDK v2 (`MCPServer`), as an HTTP client of the API
- **Decision:** `mcp_server/server.py` uses `mcp` 2.3 (`from mcp.server.mcpserver import MCPServer`; `FastMCP` was renamed in v2, as checked against the installed package). Three tools: `search`, `get_document`, `submit_feedback`. Each takes a required `caller` argument and forwards it to the API as `X-OC-User` with `X-OC-Client: mcp`. Supports stdio and streamable HTTP (`/mcp`).
- **Alternatives:** import `ContextService` in-process (fewer hops, but then MCP would be a second door with its own wiring); SDK v1 (`mcp<2`).
- **Reason:** one door. Every MCP call goes through the same API, policy and audit path as the UI. API errors become generic tool errors: 404 stays "not found" whether missing or forbidden, and 5xx never exposes details.
- **Known limit:** `caller` is a demo identity. Any agent can name any user, as for the UI selector. Real authentication (MCP auth or OAuth) would replace the `caller` argument in Phase 3; tools and core stay the same.

## D24. One small API client module shared by MCP and UI
- **Decision:** `api_client.py` holds an async client (MCP) and a sync client (Gradio), both parsing responses into the core's Pydantic models and mapping 401/404/422 to typed errors.
- **Reason:** both clients stay thin, and response schemas are defined once.

## D25. Gradio UI is a thin client of the HTTP API
- **Decision:** the UI (`ui/app.py` wiring, `ui/views.py` formatting) calls the API through `OpenContextClient` with `X-OC-Client: ui`. Hits, `hidden_count`, freshness and `is_stale` all come from the API; the UI server never connects to Postgres.
- **Reason:** one access path for every client, so the UI cannot drift from the API's rules.

## D26. "The UI never receives hidden content" is proven on recorded traffic
- **Decision:** `tests/ui/test_ui.py` records every API response the UI process receives (an httpx event hook) and asserts no canary or forbidden chunk id appears, for each demo user, across search, feedback, sources and audit.
- **Reason:** the requirement is about what reaches the client, not what it displays. Mutation check: removing the search ACL makes this test fail at the API-response stage.

## D27. Document text is HTML-escaped; an identity switch re-runs everything
- **Decision:** every document-derived string goes through `html.escape`. Changing the identity re-runs the current search, Sources and Audit as the new user; selecting a tab reloads its table.
- **Reason:** documents are untrusted input, and nothing from the previous identity may stay on screen.

## D28. Gradio telemetry and run history off by default
- **Decision:** `analytics_enabled` is off unless `GRADIO_ANALYTICS_ENABLED=True`. `launch(run_history=False)`, the footer drops the "Use via API" and "runs" links (`/gradio_api/runs` returns 404), and `show_error=False`.
- **Reason:** Gradio 6 otherwise keeps every call's outputs in browser storage, where they would survive an identity switch, and server exceptions would reach the browser.

## D29. Postgres source: one document per row plus one schema document per table
- **Decision:** each selected row becomes a document of `column: value` lines, cited as `table <schema.table>, row <key>=<value>`, with URI `postgres://<source>/<schema.table>/<key>`. Each table also yields a schema document (table comment, key, selected columns with types and comments). Tables and views are both supported.
- **Alternatives:** one document per table (rejected: no per-row freshness, citations or `get_document`); automatic foreign-key joins (rejected for Phase 1: hidden complexity). Operators use a view instead, as the sample does with `sales.contract_summary`, which put the right contract first for "When does the Polder Foods contract end?".
- **Reason:** rows are the unit people ask about, and each needs its own provenance.

## D30. Postgres reads are read-only in three layers, and columns are an allow-list
- **Decision:** (1) one `READ ONLY`, `REPEATABLE READ` transaction per snapshot with a `statement_timeout`; (2) the sample uses a SELECT-only role with `default_transaction_read_only`; (3) only configured columns are selected. Identifiers are validated in config and quoted with `psycopg.sql`; filter values are parameters. Title templates allow only `{column}` placeholders of selected columns.
- **Reason:** the connector must not change the source. A column not in the config (e.g. `internal_risk_notes`) is never read: a test revokes the reader's privilege on that column and ingest still works.

## D31. Postgres ACLs are per table, default deny; the schema document shares the table ACL
- **Decision:** `acl` is set per table in config; empty or missing means visible to nobody (warned at ingest). The schema document gets the same ACL because column names and comments can be sensitive too.
- **Known limit:** no row-level ACLs in Phase 1. A table whose rows need different audiences can be split with views (each view gets its own ACL).

## D32. Connection strings never appear in config or messages
- **Decision:** the YAML names an environment variable (`dsn_env`); a value that looks like a DSN is rejected by the variable-name pattern. Connection errors are reported by exception class only, without the driver message, which can echo parameters.
- **Reason:** "never log secrets".

## D33. "Observed" modification time when the source has none
- **Decision:** rows use `modified_column` when configured. Rows without one, and schema documents, get the snapshot time of the first ingest that saw the current content: the pipeline keeps the previous `source_modified_at` while the content hash is unchanged. The basis (`source` or `observed`) is stored in document metadata.
- **Reason:** stamping "now" on every re-ingest would make everything look fresh forever.

## D34. Postgres snapshot failures fail closed
- **Decision:** a missing table or column, or a failed connection, raises before that table's rows are yielded. The run aborts: nothing is removed and the source isn't marked ingested. `oc ingest` reports the source as ABORTED, continues with the other sources and exits 1.
- **Reason:** same rule as D5 and malformed `_acl.yaml` manifests (D6): a broken source must never silently drop or loosen access.

## D35. Eval runs through `ContextService`, the same path as every client
- **Decision:** `oc eval` asks each golden question through `ContextService.search` with channel `eval`, so it measures what the API, MCP and UI return. Every eval call is audited like any other.
- **Alternatives:** calling the retriever directly (rejected: it would skip identity resolution and validation, which are part of what must not leak).

## D36. Permission violations are counted on every case, three independent ways
- **Decision:** for every case (not only permission cases), a violation is: (1) a hit from a document the case lists as `forbidden`; (2) a canary string in the response for a user the golden file does not allow (the echoed query is excluded); (3) a hit whose stored document ACL, read straight from the store, shares no principal with the user. Any violation, or any errored case, makes `oc eval` exit 1.
- **Reason:** (1) and (2) are hand-written ground truth, independent of the code; (3) catches retrieval-filter bugs on questions nobody thought to mark. A test swaps in a retriever that ignores ACLs and checks that every violation kind is reported.

## D37. Retrieval metrics: hit@k, answer@k, MRR; no LLM judge
- **Decision:** hit@k (expected document in the top k), answer@k (expected text in one of that document's returned passages, whitespace- and case-insensitive), MRR, and staleness-flag accuracy. `--min-hit-rate` turns hit@k into a gate. `--json` writes the full report.
- **Reason:** Phase 1 has no LLM, and string checks are deterministic and cheap. With 35 sample documents hit@5 saturates, so MRR is the more sensitive signal (see `docs/eval_results.md`).

## D38. Golden set written from the documents, not from results
- **Decision:** `eval/golden.yaml` was written from the sample documents and ACLs before the first run. After the first run scored 100%, six paraphrased questions with little word overlap were added (also before running them); no case was changed to pass.
- **Reason:** an eval tuned to its results measures nothing.

## D39. One application image; models baked in, no network at runtime
- **Decision:** one `Dockerfile` image runs the API, MCP server, UI and CLI (`ingest`, `eval`). It installs CPU-only PyTorch on Linux (`[tool.uv.sources]` with the PyTorch CPU index, which removes about 15 CUDA packages from the lock), downloads the models at build time by running the real embedder and Docling once (`scripts/warm_models.py`), and then runs with `HF_HUB_OFFLINE=1` as an unprivileged user. Sample PDF/DOCX files are generated in a separate build stage, so `fpdf2` and `python-docx` stay out of the runtime image.
- **Reason:** reproducible offline startup and a smaller image. The application never phones home after the build.

## D40. Compose: one-shot `setup`, tools behind a profile
- **Decision:** `docker compose up -d` starts `db`, then a one-shot `setup` (seed the sample ops DB and its read-only role, `oc init-db`), then `api` (healthchecked), then `mcp` and `ui`. `ingest` and `eval` are `tools`-profile services run with `docker compose run --rm`. `ingest` first resets the sample file times, so staleness is relative to today rather than to when the image was built.
- **Reason:** meets "`docker compose up` plus one ingest command" with no manual steps in between.

## D41. Local-only exposure and Host-header allow-lists (DNS rebinding)
- **Decision:** compose publishes every port on `127.0.0.1` only. The API and UI use Starlette's `TrustedHostMiddleware`; the MCP server always gets explicit `TransportSecuritySettings`. All of them allow `localhost`, `127.0.0.1`, `::1` and the names in `OC_ALLOWED_HOSTS` (no wildcards). The UI is now served by mounting Gradio into a FastAPI app (`gr.mount_gradio_app`) so it gets the same check; run history stays off and Gradio's own MCP server is explicitly off.
- **Reason:** identity is not authenticated, so the services must not be reachable from other machines, or from a web page that re-points its domain at 127.0.0.1. The MCP SDK enables DNS-rebinding protection only when bound to localhost, but in a container the server must bind `0.0.0.0`. Tests check that a foreign `Host` gets 400 on the API and UI, that the MCP host and origin checks reject rebinding hosts, and that `oc mcp` always passes the settings.

## D42. Docker verification deferred until the software is final
- **Decision:** the uv quickstart was run live: API, MCP over streamable HTTP and the UI, including the Host-header checks (foreign Host: 400 on the API and UI, 421 on MCP; foreign Origin: 403 on MCP; localhost: 200), an MCP `search` call per user, and the UI identity switch. The image build was started but stopped at the user's request because it takes long on this machine (dependency download). `docker compose up` plus `run ingest` is verified once the software is final, before the Phase 1 sign-off.
- **Status:** `Dockerfile` and `docker-compose.yml` validate (`docker compose config`) but are **not yet verified end to end**.

## D43. Optional LLM Answer panel not built in Phase 1 (superseded by D44)
- **Decision:** skipped at the user's request. Phase 1 returns passages with citations and freshness; no answer generation, and no `LLMProvider` interface yet.
- **Consequence:** the UI and every client work with no LLM, as the spec requires. When answer generation is added, it must take only the caller's already-filtered hits as input, so it cannot widen access.

## D44. LLM answers: local Ollama, fed only the caller's filtered hits
- **Decision:** answer generation is added as `ContextService.answer`, exposed as `POST /v1/answer`, the MCP tool `answer` and an "Answer with LLM" button in the UI. The `LLMProvider` interface has one implementation, `OllamaProvider` (plain HTTP to Ollama's `/api/chat`, default model `qwen2.5:7b`), chosen by the user so that no content leaves the machine. `llm.provider: none` turns it off; then the endpoint answers 503 and search is unaffected.
- **Access:** `answer` runs the same permission-filtered retrieval as `search`, and the prompt is built only from those `SearchHit`s (`core/answer.py` never reads the store). A leak suite uses a model that echoes its whole prompt, checks every prompt and answer for every user and probe against the canary matrix, and was shown to fail (4 of 4 users) when retrieval was given extra groups.
- **Provenance:** the reply must cite passages as `[n]`. Citations of passages the model was not given are removed; a reply with no valid citation is withheld (`status: uncited`), `NOT_FOUND` becomes `no_answer`, and with no permitted passages the model is not called (`no_sources`). Every answer returns the numbered passages it was generated from, each with citation and freshness, and `uses_stale_sources` when a cited passage is stale.
- **Prompt injection:** passages are wrapped in `<passage>` tags (tags inside the text are stripped) and the system prompt says they are data, not instructions. This lowers the risk but does not remove it; a model can still be misled by a document the caller may read. It cannot be given content the caller may not read.
- **Audit:** action `answer`, `target_id` = model id, `returned_ids` = the chunks sent to the model, statuses `ok`, `no_answer`, `uncited`, `no_sources`, `llm_error`, `llm_disabled`. Prompts and answers are never stored or logged.
- **Not done:** answer quality is not evaluated (the golden set measures retrieval). At the time, it was not run against a live Ollama on this machine (Ollama was not installed); the provider was tested against a mock transport and the "Ollama not running" path was run live. **Later (D52):** Ollama `qwen2.5:7b` was installed, and both answering and the ontology review were run live against it.

## D45. Local URLs use 127.0.0.1, not localhost
- **Decision:** `.env` / `.env.example` and the README use `127.0.0.1:5433` for the database.
- **Reason:** since D41 the compose port is published on `127.0.0.1` only. On this Windows machine `localhost` tries `::1` first, and that attempt hangs until a timeout: a connection took 20 s instead of 0.03 s, which made every first query of the services and the test suite very slow.

## D46. OpenAI as a second LLM provider (temporary default on this machine)
- **Decision:** `OpenAIProvider` (plain HTTP to the Chat Completions API, key from the environment variable named by `llm.openai_api_key_env`, default `OPENAI_API_KEY`) sits next to `OllamaProvider`. Each provider has its own URL setting (`llm.ollama_url`, `llm.openai_base_url`; env `OC_OLLAMA_URL`, `OC_OPENAI_BASE_URL`), replacing the single `base_url`, so switching providers cannot send requests to the other one's server. The committed config still defaults to Ollama; this machine's `.env` sets `OC_LLM_PROVIDER=openai` and `OC_LLM_MODEL=gpt-4.1-mini` until Ollama is installed.
- **Reason:** the user asked for it because installing Ollama and downloading a model takes long on a slow connection. `gpt-4.1-mini` was picked from the models the key can use: low cost, quick, and not a reasoning model, so the output token limit is not used up by hidden reasoning.
- **Data:** with OpenAI, the passages the caller may read, and the question, are sent to OpenAI when an answer is requested. Nothing the caller may not read is sent (same leak suite as D44). The server logs a warning naming the host at startup. The key is only sent in the Authorization header; errors and logs never contain it or the prompt (unit-tested).
- **Live check:** six questions across all four users gave the expected results (Alice: no salary answer, 3 hidden; Bob: the Staff Engineer band with its citation; Dave: no contract answer, 6 hidden; Carol: the Polder Foods end date). In the travel-policy answer the model did not say the source was stale, although the prompt asks it to; the API's `uses_stale_sources` and the UI warning still flag it.
- **Superseded on this machine (D52):** once Ollama and `qwen2.5:7b` were installed, `.env` and `.env.example` were set back to `OC_LLM_PROVIDER=ollama` / `OC_LLM_MODEL=qwen2.5:7b`. The provider stays in the code and still works if selected explicitly, but this setup makes no external API calls: no key is set, and nothing is sent to OpenAI.

## D47. Ontology and knowledge graph built from the index, not from the sources
- **Decision:** a YAML ontology (`config/ontology.yaml`, named by `graph.ontology` in the config) declares entity types with typed properties (string, integer, number, date, boolean, enums, required), relations with domain, range and cardinality, mappings from Postgres tables to entities and relations, and which types are matched as mentions in passages. `oc ingest` (or `oc graph build`) rebuilds the `graph_entities`, `graph_relations` and `graph_mentions` tables from scratch, in one transaction, using only what ingestion already stored: each row document's rendered column values (`documents.metadata.values`, added for this) and chunk text.
- **Reason:** reading the stored rows, not the source database, means the graph can only contain columns the source config already lists (the ontology loader rejects a mapping to any other column, e.g. `internal_risk_notes`), uses the same read-only ingest path, and changes exactly when the index changes. A full rebuild keeps it simple and consistent at the sample's size.
- **Data quality:** bad rows are skipped and reported, never guessed: a value that does not fit the property type or enum, a missing required property, a duplicate entity, a label match that finds zero or several targets, or a `cardinality: one` relation with several objects (all of that subject's links are dropped).
- **Not done:** no inference or reasoning (OWL/RDFS), no entity extraction from free text beyond exact label/alias mentions, no graph in the eval, no incremental build.

## D48. Graph access: an item is visible only if every source document is
- **Decision:** graph rows carry no ACL of their own. Each entity and relation stores the ids of the documents it was built from; `oc_docs_visible(doc_ids, principals)` (SQL) is true only if the list is non-empty, every document still exists, and the caller may read **each** of them. A relation also needs both of its entities to be visible. A mention also needs the caller to read the mentioning chunk. Filtering happens in SQL; hidden items are only counted there.
- **Reason:** an entity merged from several rows (for example a Person created from a customer row) would otherwise reveal what one of its sources says to a caller who may read only another. The intersection rule makes merging make items *harder* to see, never easier, and a deleted document hides what it produced (fail closed).
- **Tests:** `tests/permissions/test_graph_leaks.py` (visibility matrices per user for entities, relations and search; secrets never in any payload; schema per user; unknown ids look like forbidden ones; audit; API routes; a deleted source; a mixed-ACL ontology). Mutations checked by hand: removing the object check, using any-of instead of all-of, or dropping the chunk ACL on mentions each make the suite fail.

## D49. Graph endpoints and tools
- **Decision:** API `POST /v1/entities/search`, `GET /v1/entities/{id}`, `GET /v1/graph/schema`; MCP tools `find_entities`, `get_entity`, `graph_schema`; a **Knowledge graph** tab in the UI. Every entity and relation lists its source documents with freshness; every mention has a citation. Malformed, missing and forbidden ids all give the same 404 / "entity not found". The schema lists only types and relations the caller can see at least one instance of. All calls are audited (`find_entities`, `get_entity`, `graph_schema`). `retrieval.report_hidden_count: false` turns off the graph's hidden counts too (they are then `null`, and not even computed).

## D50. Automatic re-ingest by polling fingerprints (`oc watch`)
- **Decision:** `oc watch` polls every source (default every 30 s) and compares a fingerprint with the one stored in `ingest_state` (migration 004) after the last clean ingest. Folder: relative path, size and mtime of every file, `_acl.yaml` included (no file is read). PostgreSQL: a hash of the documents the connector would yield, from its read-only snapshot. Both include the source's config. A changed source is re-ingested through the same `IngestRunner` as `oc ingest`, under a PostgreSQL advisory lock so the two never run together; the graph is rebuilt afterwards and when the ontology file changes. The launcher starts the watcher.
- **Reason:** the user asked for new files to be picked up without running `oc ingest`. Polling works the same for folders and databases, needs no new dependency (file-system events miss network drives and do not cover databases), and survives restarts because the state is in the store: changes made while it was off are found on the next start.
- **Safety:** a change is ingested only when it has been stable for two polls, so a half-copied file is not ingested. Ingestion keeps its fail-closed rules (unknown ACL means nobody; an aborted run changes nothing). A source whose ingest failed is not retried until it changes again. The fingerprint is taken before the run, so a change during the run triggers another one. Logs name sources and counts only (tested with canary strings).
- **Limits:** a changed source is re-ingested in full; a database source is read on every poll (fine for the sample, costly for big tables; change data capture would replace it); the API reads the ontology at start-up.

## D51. `oc ontology draft` proposes an ontology from the source schema, and never applies it
- **Decision:** `oc ontology draft` reads the PostgreSQL catalog for every table the source config already selects (read-only, under the source's statement timeout) and writes a candidate YAML next to `graph.ontology`. It infers type names from table names, keys from the configured key, labels from conventional columns (`name`, `title`, …), properties with datatypes and enums from declared enum types and value sampling of a fixed list of low-cardinality column names, and relations from foreign keys (when both tables are configured) or from `<singular>_<label>` / `<singular>_id` columns. The configured ontology is reused as a prior by default: existing type names, labels, aliases, properties, relations and mentions are kept unless their columns are no longer selected. `--ignore-existing` drafts from the database alone. The draft is validated by the same `Ontology.model_validate` and `check_sources` used at start-up, and the command prints counts, notes and a diff against the configured file.
- **Reason:** the user expected the schema to inform the ontology automatically. This covers the mechanical part (names, columns, keys, foreign keys, enums) deterministically and offline, with no model call, and leaves the judgement calls (type names, which relations matter, mention list) to a reviewer. Reusing the existing file keeps hand-written descriptions and naming stable across runs.
- **Safety:** the draft is never loaded automatically; it is written to `ontology.draft.yaml` (or `--out`) and refuses to overwrite without `--force`. Tables without an ACL are skipped and named in the notes, preserving the fail-closed rule. A configured key that is not a real unique constraint (a view, or an unenforced key) is reported rather than trusted. Long-text columns are not mapped by default. No document text is read and, without `--llm`, no model is called (D52).
- **Tests:** `tests/unit/test_ontology_draft.py` (generation from hand-built table metadata, foreign-key and column-name relations, prior reuse, unique names, datatype mapping, overwrite refusal) and `tests/integration/test_ontology_draft_db.py` (the real sample schema, the view with no foreign keys, the empty diff after prior reuse).
- **Limits:** drawing conclusions from free text, OWL/RDFS inference, metric suggestions, text-to-SQL and automatic application remain out of scope (D47). A view has no foreign keys, so its relations come only from the column-name rule or the existing file. Value sampling is a full scan of the selected tables; `--no-profile` skips it on large sources.

## D52. An optional local-LLM review pass for ontology drafts
- **Decision:** `oc ontology draft --llm` runs the deterministic draft first, then sends it to the configured LLM (local Ollama by default) with the table and column names, PostgreSQL types, keys, foreign keys and sampled enum values. The model may only rename existing types, properties and relations and write one-sentence descriptions. It cannot add, remove, merge or remap anything. Suggestions are checked: unknown entries are ignored, names must match the ontology's name pattern, collisions are dropped, and a reply that is not JSON keeps the deterministic draft. The result is still validated by `Ontology.model_validate` and `check_sources`, written to the same candidate file, and never applied. Without `--llm` no model is called.
- **Reason:** the mechanical pass produces safe but flat names (`Product`, `list_price_eur`) and database-style descriptions. A local model can improve type and relation names and write descriptions a reviewer can edit, without sending documents or row content anywhere. Keeping it opt-in preserves a reproducible, offline default.
- **Safety:** the default provider is Ollama on `127.0.0.1`; nothing leaves the machine unless the config explicitly selects another server or the OpenAI provider. Only schema metadata is sent, never document text or row values beyond the enum sampling. An ungrounded suggestion cannot change a mapping, key, label, alias, datatype or enum. A transport/model error aborts the command with a safe message; no partial draft is written. The review pass has no write path of its own.
- **Tests:** `tests/unit/test_ontology_draft.py` covers renames across types, properties, relations and mentions, description application, unknown/invalid/colliding suggestions, fenced JSON, a non-JSON reply, a failed LLM call and a prompt that contains schema names but no rows. Also run live against the sample database with Ollama `qwen2.5:7b`.
- **Limits:** quality depends on the installed model; the prompt is refused above 40,000 characters rather than truncated; suggestions are not evaluated for semantic correctness, so a person must still review the file. The pass does not discover new relations, infer from documents or apply anything.

## D53. OWL/Turtle exchange with TrustGraph — an authoring loop, not a new graph store
- **Decision:** `oc ontology export` renders an ontology YAML as OWL/Turtle (`config/ontology.owl` by default, `--stdout` to a pipe, `--from FILE` for a candidate draft) and `oc ontology import FILE` merges an edited Turtle file back into a **candidate draft** (`ontology.draft.yaml`), printed with the diff and the notes. Classes map to `owl:Class`, properties to `owl:DatatypeProperty` with XSD ranges, `required` to `owl:minCardinality 1`, enums to `oc:allowedValues`, relations to `owl:ObjectProperty` with `rdfs:domain`/`rdfs:range`, and `cardinality: one` to `owl:FunctionalProperty`. Export is dependency-free; import needs the optional `trustgraph` extra (`rdflib>=7`). TrustGraph Workbench (or Protégé) can edit the file; the YAML stays authoritative and the graph, API, MCP and ACL rule are unchanged.
- **Reason:** the user asked to use TrustGraph with the local Ollama setup for ontologies. Neither TrustGraph nor Omnigraph induces an ontology from a database schema; TrustGraph consumes an ontology and uses it to guide extraction. Plugging it into the request path would mean a second store and re-proving D48's all-source ACL rule on a different engine, so this slice takes the interoperable part only: a standard exchange format and a graphical editor, while creation stays local (`oc ontology draft --llm`, D52).
- **Mapping of what OWL cannot express:** tables, keys, label templates, aliases, mention types and the exact column mapping travel as `oc:` annotations (`oc:table`, `oc:key`, `oc:labelTemplate`, `oc:alias`, `oc:column`, `oc:allowedValues`, `oc:target`). Import matches by table/column annotation first, then by exact name; renames are applied to types, properties, relations, mappings and mentions together. A class without a table, an unmapped property, or a relation without a mapping is reported and ignored, never invented. Unknown domains/ranges keep the draft's value and say so. The result is validated by `Ontology.model_validate` and `check_sources` and is **never applied**.
- **Tests:** `tests/unit/test_ontology_owl.py` (13 tests: round trip of the sample vocabulary incl. datatypes, required, enums, descriptions and cardinality; string escaping; renames via table/column and via relation mapping; collision, unknown-domain and unmapped-class/relation notes; exporting a draft with `--from`; the missing-extra message). The live check exported the sample ontology, renamed `Product` and `list_price_eur` in the Turtle, and imported it into a validated draft that showed exactly those two changes; `Person` (a type built only as a relation target, with no table) round-trips as a class and keeps its description. The hands-on walkthrough, including new tables, is in `docs/ontology-exchange.md`.
- **Limits:** one-way for the first iteration (manual file exchange); no REST/WebSocket automation of the TrustGraph import; no SHACL, SPARQL, inference or TrustGraph retrieval. Matching is exact, not fuzzy. OWL datatype properties are global, so two types that use the same property name are exported as one property with two domains; keep property names distinct if you want independent renames. `deploy/trustgraph/` documents the external stack but is not part of `docker-compose.yml`; nothing in the request path depends on it.


## D54. Ontology proposals from new documents with local Ollama
- **Decision:** `oc ontology propose` reads chunks whose content hash is not in `ontology_proposal_state` (migration 005), sends their text plus the current vocabulary to the configured LLM, and merges the suggested NEW types and relations into a validated candidate YAML (`config/ontology.proposed.yaml` by default). It never changes mappings or mentions and never applies the file. `graph.proposal.enabled: true` makes `oc watch` run the same step after a re-ingest and overwrite the candidate; `--all` ignores the state table. `--max-chunks` and `--max-chars` cap one run.
- **Reason:** the user asked for ontologies to be updated as new data arrives, using TrustGraph and Ollama. TrustGraph consumes an ontology rather than inducing one (D53), and the schema draft (D51/D52) only sees Postgres. A local model can read new passages and grow the vocabulary, while the human-reviewed YAML stays authoritative.
- **Safety:** only a local Ollama server is accepted (`require_local_llm` refuses OpenAI and non-loopback URLs) because document text is sent, unlike the schema-only review (D52). Every suggestion is checked: existing names are skipped, invalid names/datatypes are dropped with a note, and relation domains/ranges must resolve to existing or proposed types. The result is validated by `Ontology.model_validate` and `check_sources`; no mapping, key, label, alias, mention or enum is changed. Chunk hashes are recorded only after a draft is produced, so a failed or non-JSON reply is retried next run.
- **Limits:** proposed types have no table mapping, so they build no graph entities or mentions until a source table maps to them; this is vocabulary growth for review and OWL exchange. One proposal run reads at most `max_chars` of new text; quality depends on the model; nothing is applied automatically. Proposal clients use at least a 600 s timeout (cool model loading plus CPU inference exceeds the 180 s interactive limit), and the UI reports failures instead of leaving the button silent.

## D55. Ontology diagram and a propose button in the Gradio UI (button removed in D60)
- **Decision:** the **Knowledge graph** tab gains (a) an SVG diagram of the caller's visible ontology, built from the existing `GET /v1/graph/schema` payload (types as nodes, relations as arrows with name and cardinality, entity counts and property counts on each node, descriptions in hover titles), and (b) a **Propose ontology from new data** button that runs the D54 pass with this process's settings and shows the counts, the names it added, the candidate path and notes. The diagram is regenerated when the tab is opened and when the demo identity changes.
- **Reason:** people asked to see the ontology, not only one entity at a time, and to trigger the new-data proposal without a terminal. Reusing `graph_schema` keeps D48: a type or relation appears only if the caller may read every source it was built from, and no new read path is added. Rendering is plain SVG generated in `views.py`, so the UI stays offline-capable (no CDN graph library).
- **Safety:** the proposal is an operator action, not a caller request. It is not an API route (the demo-identity API must not expose a write that reads all chunks regardless of ACLs); `oc ui` builds the same local-Ollama-only runner as the CLI (`require_local_llm`) and never applies the candidate. The UI binds loopback by default and keeps the existing Host-header check. Gradio's queue runs the click in the UI process; failures become a status message, not a stack trace.
- **Limits:** the diagram shows only types with at least one visible entity (a restricted type is absent, not greyed out), and relations whose endpoint is not visible are not drawn. Layout is a deterministic circle: fine for tens of types, not for large ontologies. The propose button overwrites an existing candidate file and needs the UI process to have the same `OC_DATABASE_URL`/LLM environment as the API; it is disabled when `oc ui` is started without settings.

## D56. Spreadsheets are ingested as searchable documents, not graph entities
- **Decision:** `.xlsx` joins `.pdf`/`.docx` in the Docling parser (`ml` extra) and the folder registry maps it to the spreadsheet media type. Docling converts each sheet to Markdown tables; the result is chunked like any other document, so a dropped workbook becomes searchable and answerable with page-level citations and the folder's normal ACL and freshness rules. `.xls` and `.csv` remain unsupported.
- **Reason:** users placed files such as `party budget1.xlsx` in a configured folder and expected the assistant to answer from them (photography budget: $2,950). The installed Docling already parses XLSX via openpyxl, so this needed no new dependency or ingestion path.
- **Boundary:** spreadsheets, like all folder documents, create no graph entities. The graph still comes only from Postgres row mappings (D47) plus mentions of entities that those mappings created; proposed types remain vocabulary until a table maps to them (D54). Automatic LLM entity extraction and auto-applied proposal types were considered and rejected for this change; the chosen policy keeps new files searchable while the ontology stays reviewable YAML.
- **Limits:** a workbook is one citation page and its rows can span chunks; merged cells, charts and formulas are converted as displayed, not evaluated; `.xls`/`.csv` files are skipped. The watcher must be restarted once after upgrading to load the new parser; `oc ingest` uses it immediately.

## D57. Adding files and editing `_acl.yaml` from the UI, for an admin group only
- **Decision:** two new UI tabs, **Add data** and **Access**, over four API routes: `GET /v1/admin/access` (folders, files, rules and the demo users who can read each file; no content), `POST /v1/admin/access/preview` (who gains and who loses access, nothing saved), `PUT /v1/admin/access` (save a folder's `_acl.yaml`) and `POST /v1/admin/upload` (one new file, base64 in JSON, `201`). The logic lives in `core/folder_admin.py` behind `ContextService`; the UI and API stay thin. Only members of `admin.group` (default `admins`; demo user `admin`) may call them: others get `403`, unknown users `401`. There are no MCP tools for these actions.
- **Reason:** people adding documents do not know the `_acl.yaml` format, and a file nobody's rule covers is visible to nobody. The user asked for a layman-friendly way to add data and set access, restricted to an admin, with a warning before existing rules change.
- **Safety:** every call is audited (`admin_access_overview`, `admin_preview_acl`, `admin_set_acl`, `admin_upload`, with `ok`, `forbidden`, `invalid`, `conflict` or `error`), denials included. The admin identity is in no reader group, and the admin screens receive names and rules only, never document text. Folder and file names are checked segment by segment and must resolve inside the source; only ingestible extensions are accepted; `_acl.yaml` and dotfiles cannot be uploaded; an existing file is never overwritten (`409`); principals must be known groups or demo users; size is capped by `admin.max_upload_mb`. Previews resolve ACLs with `FolderConnector` itself (the proposed manifest swapped in), so "gains/loses" matches what ingestion will do. A save carries the `version` (hash) of the `_acl.yaml` it was made against and is refused with `409` if the file changed since; the replaced file is copied to `admin.backup_dir` first, and writes are atomic (dot-prefixed temp file, which the connector and ingest skip, then rename). An upload writes its rule before the file, so the file never exists under a wider rule. Adding a per-file rule in a folder without its own `_acl.yaml` creates one whose `default` is the rule the folder already inherited, so the other files keep their access. An upload into a folder that no rule covers must choose readers.
- **UI shape:** kept deliberately small after a first version proved too busy. **Add data** has one "Who may read it" list, pre-ticked with the folder's current readers (unchanged ticks leave the rule alone), with single people and "new subfolder" in closed sections. **Access** changes one target at a time (the whole folder, or one file; a file set back to the folder's readers loses its own rule), then **Check the change** and **Yes, save**, which only appears after a check that found a change. The admin group and admin-only users are not offered as readers. "Use the parent folder's rule" exists in the API (`inherit`) but not in the UI.
- **Limits:** demo identity, not authentication: anyone who can reach the API can name the `admin` user, exactly as for every other user (keep it bound to loopback, D41; D4). Changes take effect at the next ingest (about a minute with `oc watch`); until then search uses the previous rules, so removing access is not instant. Only folder sources can be managed; Postgres table ACLs stay in the config file. Files cannot be deleted or renamed from the UI. The UI does not edit `users.yaml` (groups and people).
- **Rules for missing files:** a `files:` entry whose file is no longer in the folder is kept exactly as stored when the folder is saved (it may be sent back unchanged or left out, not edited). Before this, such an entry made every save of the folder fail; dropping it instead would let the file fall back to a possibly looser default if it is copied back.

## D58. Re-ingest skips documents that did not change
- **Decision:** `IngestPipeline.run` compares each document from the connector with its stored version and skips parsing, embedding and writing when the content hash, ACL, media type, effective modification time, metadata (which now records the chunking settings) and, for database rows, the title all match. Skipped documents count as seen (they are not removed) and are reported as `unchanged=` by `oc ingest` and `oc watch`. Anything else rewrites the document in full, as before.
- **Reason:** a user copied a 2.2 MB book PDF into a folder source. Every later change, including a small file added from the **Add data** tab, re-parsed that PDF with Docling (about 7 minutes on CPU), so the new file was not searchable for minutes, and closing the launcher mid-run lost the work.
- **Safety:** a document is skipped only if its ACL is identical to the stored one, so a skip can never keep a looser rule; an ACL change alone rewrites the document and its chunks. A document that fails is still removed (D5's fail-closed rule; the failure test now edits the file so it is rebuilt). Unchanged documents keep their old `ingested_at`, which therefore means "when this content was last processed".
- **Limits:** a run still reads and hashes every file and row (cheap compared with parsing). A change to the parser or embedding code is not detected; delete the store or change a chunking setting to force a rebuild. The first run after this change rebuilds everything once. A new large file still blocks the source for as long as it takes to parse.

## D59. A debug banner shows what ingestion is doing
- **Decision:** the ingest worker (`oc watch`, `oc ingest`) writes its current phase and source id to a one-row table `ingest_activity` (migration 006, best effort: ingestion never fails because of it). `GET /v1/status/ingest` returns it when `debug.ingest_status` is on (default off; on in the sample config) and `{"enabled": false}` otherwise. The UI polls it every 5 seconds and shows one line marked DEBUG. A working phase whose advisory ingest lock is no longer held (checked in `pg_locks`, current database only) is reported as `interrupted`; an idle or waiting watcher that has not written for three poll intervals as `stopped`.
- **Reason:** after an upload the user could not tell whether the file was still being processed, the watcher was busy with a large file, or the launcher was closed.
- **Safety:** the banner is shown to every identity, so it carries no file names and no document counts (either would reveal documents a user may not read, beyond the source list everyone already sees). For the same reason the endpoint needs no identity and is not audited, like a health check: it returns no content.
- **Limits:** the phase is per worker run, not per file, so it cannot say when one specific file becomes searchable. Two workers on one database (not supported anyway) would overwrite each other's row.

## D60. The watcher applies ontology proposals; the UI propose button is removed
- **Decision:** with `graph.proposal.auto_apply` (default off; on in the sample config) the watcher, after a proposal that found something, adds the new types and relations to `graph.ontology` (`ontology_propose.apply_proposal`). The UI's **Propose ontology from new data** button and its runner are removed; `oc ui` no longer reads settings. `ContextService` reloads the ontology file when its modification time changes (a file that no longer loads keeps the previous version), so the API follows without a restart. `oc ontology propose` still only writes a candidate.
- **Reason:** the user asked for the ontology to update itself and for the button to go. The button also ran for any demo identity and showed type names the model derived from all new chunks, including documents that identity may not read, which conflicts with the rule that no client receives what its caller may not see.
- **Safety:** add-only: entries are inserted as text at the end of the `types:` and `relations:` sections (comments and every existing entry kept; a flow-style section is refused), the result is validated with the normal loader and must differ from the old file only by the added names (same mappings and mentions), the file must be unchanged since it was read, the previous file is copied to `graph.proposal.backup_dir` (default `config/ontology_backups/`, gitignored), and the replace is atomic. A failure leaves the file as it was and is logged as `ontology not updated: …`. Logs give counts and paths, not names. A proposed type has no mapping, so it builds no entities and, because `/v1/graph/schema` lists only types with visible entities, no caller sees it.
- **Trade-off:** no person reviews the model's suggestions before they enter `ontology.yaml`; unhelpful types accumulate as vocabulary until someone removes them. D54's "never applied" now holds only for the CLI and for `auto_apply: false`.

## D61. Entities from documents with the local LLM (prototype)
- **Decision:** with `graph.extraction.enabled` (default off) the watcher reads a few documents per poll (`max_documents_per_run`, new content first) and asks the local Ollama model for entities of the ontology's types (or only `graph.extraction.types`), newest documents first. The checked result is stored per document in `graph_extractions` (migration 007) with the document's content hash and a hash of the vocabulary, and the graph build turns it into entities and relations. `oc graph extract [--limit N]` does the same by hand and rebuilds the graph.
- **Reason:** the user asked for documents (for example a `designers/` folder added through the UI) to produce graph entities, which until now only table rows could (D60's proposed types stayed empty).
- **Permissions:** an extracted entity's sources are the documents it was found in, so `oc_docs_visible` shows it only to callers who may read every one of them; an entity found in two documents with different ACLs needs both. A name that matches an entity built from rows (same type, label or alias) refers to that entity and leaves it unchanged (no source, property or alias added), so relations such as `pilot_customer → Northwind Logistics` work without making the customer harder or easier to see; the relation itself carries the document as its source. Other names get ids with a `doc-` prefix (`Person:doc-Ayesha-Khan`). For a type that an entity mapping builds (Product, Customer, Contract), documents never create entities: the table is the authority. A first version left table-built types out altogether; a dry run showed the model files designers under the existing `Person` type, so that version found nothing. A changed document's stored result is ignored until it is read again (hash mismatch); a deleted document's row is removed.
- **Checks against invented data:** the type, each property (datatype, enum) and each relation (declared, matching domain and range) must fit the ontology; the entity name and each non-boolean property value must occur in the text that was sent; a relation object must be an extracted entity of the range type, and one named in the text but not listed by the model is added. A reply that is not JSON is stored as "nothing found" (not retried until the document or vocabulary changes); an LLM failure stops the run and the documents stay due. Only a loopback Ollama URL is accepted (as for proposals). Logs carry counts, never names or text.
- **Trade-off:** still a model's reading: a real name can get a wrong type or property, and the same person written two ways is two entities. Only the first `max_chars` (6000) of a document are read. About a minute per document with `qwen2.5:7b`, so a large folder takes hours on first run. Off in the sample config.

## D62. A Settings tab switches the LLM; document text may go to OpenAI if an admin allows it
- **Decision:** a **Settings** tab (admins only, `GET/PUT /v1/admin/settings/llm`, audited) chooses the model: local Ollama, OpenAI or off, the model name, and `llm.allow_remote_documents`. The choice is saved to `config/runtime_settings.yaml` (gitignored), which overrides `llm.provider`, `llm.model` and `llm.allow_remote_documents` from `open_context.yaml` and the `OC_LLM_*` environment. The API rebuilds its answer model when the file changes (no restart); the watcher reloads settings on every check. The OpenAI key is never entered, stored or returned: the tab only shows whether `OPENAI_API_KEY` is set where the API runs. On this machine the file now selects `gpt-4.1-mini` with `allow_remote_documents: true`, and `graph.extraction.enabled` is on in the sample config.
- **Reason:** the user asked for OpenAI for testing because local `qwen2.5:7b` is slow (the designers demo took about 7 minutes from copying the folder to entities in the graph with Ollama, 41 s with OpenAI), and for a place to switch back to Ollama later.
- **Conflict flagged and decided by the user:** ontology proposals (D54) and entity extraction (D61) read every new document whatever its ACL, so with OpenAI confidential text (HR, finance, executives) leaves the machine. Until now `require_local_llm` refused that. The user was asked and chose "everything on OpenAI". It stays opt-in: `allow_remote_documents` defaults to false, the tab says plainly that confidential files are sent, and the watcher logs `document text is sent to <host>` each time it builds such a client. Answers are unchanged (D44, D46): only passages the caller may read are sent.
- **Also:** proposal and extraction clients get `max_output_tokens` ≥ 2000 (long JSON replies). The extraction prompt now asks for every named entity of the listed types, not only clearly described ones (OpenAI skipped a designer otherwise), and names longer than 8 words are dropped (models copied description sentences as names).
