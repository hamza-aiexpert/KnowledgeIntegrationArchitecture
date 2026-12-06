-- Knowledge graph built from ingested documents (see core/ontology.py).
--
-- Access is never stored on graph rows. Each entity and relation lists the
-- documents it was built from, and it is visible only if the caller may read
-- EVERY one of them (oc_docs_visible). A mention also needs the mentioning chunk.
-- A document that no longer exists makes the item invisible (fail closed).

CREATE TABLE graph_entities (
    id                  text PRIMARY KEY,
    type                text NOT NULL,
    label               text NOT NULL,
    aliases             text[] NOT NULL DEFAULT '{}',
    properties          jsonb NOT NULL DEFAULT '{}'::jsonb,
    source_document_ids text[] NOT NULL CHECK (cardinality(source_document_ids) > 0),
    built_at            timestamptz NOT NULL
);
CREATE INDEX graph_entities_type ON graph_entities (type);
CREATE INDEX graph_entities_label ON graph_entities (lower(label));

CREATE TABLE graph_relations (
    subject_id          text NOT NULL REFERENCES graph_entities (id) ON DELETE CASCADE,
    predicate           text NOT NULL,
    object_id           text NOT NULL REFERENCES graph_entities (id) ON DELETE CASCADE,
    source_document_ids text[] NOT NULL CHECK (cardinality(source_document_ids) > 0),
    PRIMARY KEY (subject_id, predicate, object_id)
);
CREATE INDEX graph_relations_object ON graph_relations (object_id);

CREATE TABLE graph_mentions (
    entity_id   text NOT NULL REFERENCES graph_entities (id) ON DELETE CASCADE,
    chunk_id    text NOT NULL REFERENCES chunks (id) ON DELETE CASCADE,
    match_start integer NOT NULL CHECK (match_start >= 0),
    match_end   integer NOT NULL CHECK (match_end > match_start),
    PRIMARY KEY (entity_id, chunk_id)
);
CREATE INDEX graph_mentions_chunk ON graph_mentions (chunk_id);

-- True iff doc_ids is non-empty, every id exists, and the principals may read each.
-- Callers must pass de-duplicated ids (the builder stores them sorted and unique).
CREATE FUNCTION oc_docs_visible(doc_ids text[], principals text[]) RETURNS boolean
LANGUAGE sql STABLE AS $$
    SELECT cardinality(doc_ids) > 0
       AND (SELECT count(*) FROM documents d
            WHERE d.id = ANY (doc_ids) AND d.acl && principals) = cardinality(doc_ids)
$$;
