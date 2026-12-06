-- What was last ingested, as fingerprints (see core/ingest/watch.py).
-- Keys: 'source:<id>' (the source's files or rows plus its config) and
-- 'graph' (the ontology file). Hashes only; no content is stored here.
CREATE TABLE ingest_state (
    key         text PRIMARY KEY,
    fingerprint text NOT NULL,
    updated_at  timestamptz NOT NULL DEFAULT now()
);
