-- Audit log and feedback.

-- One row per call into the core service, whatever the client (api, mcp, ui, cli).
-- returned_ids lists exactly the chunk/document ids sent back to the caller.
CREATE TABLE audit_log (
    id            bigserial PRIMARY KEY,
    at            timestamptz NOT NULL DEFAULT now(),
    user_id       text NOT NULL,
    principals    text[] NOT NULL,
    action        text NOT NULL,
    channel       text NOT NULL,
    query         text,
    target_id     text,
    returned_ids  text[] NOT NULL DEFAULT '{}',
    hidden_count  integer,
    status        text NOT NULL,
    duration_ms   integer
);
CREATE INDEX audit_log_user_at ON audit_log (user_id, at DESC);

-- Feedback keeps a snapshot of what it refers to, so it survives re-ingest
-- (chunks are rewritten on every ingest; no foreign key on purpose).
CREATE TABLE feedback (
    id           bigserial PRIMARY KEY,
    at           timestamptz NOT NULL DEFAULT now(),
    user_id      text NOT NULL,
    chunk_id     text NOT NULL,
    document_id  text NOT NULL,
    source_id    text NOT NULL,
    chunk_hash   text NOT NULL,
    query        text,
    rating       smallint NOT NULL CHECK (rating IN (-1, 1)),
    comment      text CHECK (comment IS NULL OR length(comment) <= 2000)
);
CREATE INDEX feedback_chunk ON feedback (chunk_id);
