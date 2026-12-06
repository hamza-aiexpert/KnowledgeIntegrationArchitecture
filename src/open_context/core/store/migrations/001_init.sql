-- Open Context store schema v1.
-- {dim} is replaced with the configured embedding dimension.

CREATE TABLE sources (
    id               text PRIMARY KEY,
    kind             text NOT NULL,
    description      text NOT NULL DEFAULT '',
    stale_after_days integer NOT NULL CHECK (stale_after_days > 0),
    last_ingested_at timestamptz,
    updated_at       timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE documents (
    id                 text PRIMARY KEY,
    source_id          text NOT NULL REFERENCES sources (id) ON DELETE CASCADE,
    uri                text NOT NULL,
    title              text NOT NULL,
    media_type         text NOT NULL,
    content_hash       text NOT NULL,
    source_modified_at timestamptz NOT NULL,
    ingested_at        timestamptz NOT NULL,
    acl                text[] NOT NULL,
    metadata           jsonb NOT NULL DEFAULT '{}'::jsonb,
    UNIQUE (source_id, uri)
);

-- ACL and freshness are denormalised onto every chunk so the retrieval query can
-- filter on them in the same WHERE clause that ranks candidates.
CREATE TABLE chunks (
    id                 text PRIMARY KEY,
    document_id        text NOT NULL REFERENCES documents (id) ON DELETE CASCADE,
    source_id          text NOT NULL REFERENCES sources (id) ON DELETE CASCADE,
    source_uri         text NOT NULL,
    ordinal            integer NOT NULL,
    text               text NOT NULL,
    context            text NOT NULL DEFAULT '',
    content_hash       text NOT NULL,
    location           jsonb NOT NULL,
    ingested_at        timestamptz NOT NULL,
    source_modified_at timestamptz NOT NULL,
    acl                text[] NOT NULL,
    embedding          vector({dim}) NOT NULL,
    tsv                tsvector GENERATED ALWAYS AS
                         (to_tsvector('english'::regconfig, context || ' ' || text)) STORED,
    UNIQUE (document_id, ordinal)
);

CREATE INDEX chunks_embedding_hnsw ON chunks USING hnsw (embedding vector_cosine_ops);
CREATE INDEX chunks_tsv_gin ON chunks USING gin (tsv);
CREATE INDEX chunks_acl_gin ON chunks USING gin (acl);
CREATE INDEX chunks_source_idx ON chunks (source_id);
CREATE INDEX documents_source_idx ON documents (source_id);
