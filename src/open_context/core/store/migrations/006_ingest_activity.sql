-- What the ingest worker (`oc watch` or `oc ingest`) is doing right now, for the
-- optional debug banner in the UI (D59). One row. It holds a phase, a source id
-- and times only: no file names, counts or content.
CREATE TABLE ingest_activity (
    id          smallint PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    phase       text NOT NULL,
    source_id   text,
    started_at  timestamptz NOT NULL DEFAULT now(),
    updated_at  timestamptz NOT NULL DEFAULT now(),
    heartbeat_s integer
);
