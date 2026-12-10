-- Entities a local LLM found in one document (D61, core/graph/extract.py).
-- One row per document. The graph build uses a row only while the document
-- still has this content_hash, so a changed or deleted document drops its
-- entities. `vocab` identifies the entity types the document was read for: a
-- changed vocabulary makes the document due again. The entities become graph
-- items whose only source is this document, so they follow its ACL.
CREATE TABLE graph_extractions (
    document_id  text PRIMARY KEY,
    content_hash text NOT NULL,
    vocab        text NOT NULL,
    model        text NOT NULL,
    entities     jsonb NOT NULL,
    extracted_at timestamptz NOT NULL DEFAULT now()
);
