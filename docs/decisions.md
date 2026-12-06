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
