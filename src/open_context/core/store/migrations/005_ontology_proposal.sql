-- Chunk content hashes already sent to the local LLM for ontology proposals.
-- Only hashes (no content), so the next proposal run sends only new text.
-- See core/ontology_propose.py.
CREATE TABLE IF NOT EXISTS ontology_proposal_state (
    content_hash text PRIMARY KEY,
    proposed_at  timestamptz NOT NULL DEFAULT now()
);
