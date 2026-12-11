-- AI assistance layer: prompt version registry, append-only review history, integrity guard on
-- ai_outputs (created in 0001) and a view linking AI draft contracts to their review state.

-- Exact prompt content used by AI outputs. A (prompt_id, version) is immutable once recorded.
CREATE TABLE ai_prompt_versions (
    prompt_id       TEXT NOT NULL,
    prompt_version  INTEGER NOT NULL CHECK (prompt_version >= 1),
    task_type       TEXT NOT NULL,
    content_sha256  TEXT NOT NULL CHECK (content_sha256 ~ '^[0-9a-f]{64}$'),
    content         TEXT NOT NULL,
    registered_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (prompt_id, prompt_version)
);
CREATE TRIGGER ai_prompt_versions_append_only BEFORE UPDATE OR DELETE ON ai_prompt_versions
    FOR EACH ROW EXECUTE FUNCTION forbid_mutation();

-- Every human review decision on an AI output (append-only).
CREATE TABLE ai_output_reviews (
    review_id     BIGSERIAL PRIMARY KEY,
    output_id     TEXT NOT NULL REFERENCES ai_outputs(output_id),
    from_status   TEXT NOT NULL CHECK (from_status IN ('draft', 'reviewed')),
    to_status     TEXT NOT NULL CHECK (to_status IN ('reviewed', 'accepted', 'rejected')),
    reviewer      TEXT NOT NULL CHECK (length(reviewer) > 0),
    reviewer_type TEXT NOT NULL CHECK (reviewer_type = 'human'),
    notes         TEXT,
    reviewed_at   TIMESTAMPTZ NOT NULL
);
CREATE INDEX ai_output_reviews_output ON ai_output_reviews (output_id, reviewed_at);
CREATE TRIGGER ai_output_reviews_append_only BEFORE UPDATE OR DELETE ON ai_output_reviews
    FOR EACH ROW EXECUTE FUNCTION forbid_mutation();

CREATE INDEX ai_outputs_status_created ON ai_outputs (status, created_at DESC);

-- Integrity guard for ai_outputs:
-- * INSERT: only 'draft' (or guardrail-'rejected') without reviewer fields;
-- * UPDATE: only forward review transitions, with a reviewer; everything except the review
--   fields (status, reviewed_by, reviewed_at, review_notes) is immutable;
-- * DELETE: forbidden (AI outputs, including rejected ones, are retained).
CREATE FUNCTION ai_outputs_guard() RETURNS trigger AS $$
DECLARE
    review_keys TEXT[] := ARRAY['status', 'reviewed_by', 'reviewed_at', 'review_notes'];
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'ai_outputs rows cannot be deleted';
    END IF;
    IF NEW.payload->>'status' IS DISTINCT FROM NEW.status THEN
        RAISE EXCEPTION 'ai_outputs.status must match payload status';
    END IF;
    IF TG_OP = 'INSERT' THEN
        IF NEW.status NOT IN ('draft', 'rejected') OR NEW.reviewed_by IS NOT NULL
           OR NEW.reviewed_at IS NOT NULL THEN
            RAISE EXCEPTION 'new AI outputs must be inserted as draft or rejected, unreviewed';
        END IF;
        RETURN NEW;
    END IF;
    IF NEW.output_id <> OLD.output_id OR NEW.provider <> OLD.provider OR NEW.model <> OLD.model
       OR NEW.task_type <> OLD.task_type OR NEW.prompt_id <> OLD.prompt_id
       OR NEW.prompt_version <> OLD.prompt_version OR NEW.created_at <> OLD.created_at
       OR (NEW.payload - review_keys) IS DISTINCT FROM (OLD.payload - review_keys) THEN
        RAISE EXCEPTION 'only review fields of an AI output may change';
    END IF;
    IF NEW.status IS DISTINCT FROM OLD.status THEN
        IF NOT ((OLD.status = 'draft' AND NEW.status IN ('reviewed', 'accepted', 'rejected'))
                OR (OLD.status = 'reviewed' AND NEW.status IN ('accepted', 'rejected'))) THEN
            RAISE EXCEPTION 'invalid AI output review transition % -> %', OLD.status, NEW.status;
        END IF;
        IF NEW.reviewed_by IS NULL OR NEW.reviewed_at IS NULL THEN
            RAISE EXCEPTION 'AI output review requires reviewer and time';
        END IF;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER ai_outputs_guard BEFORE INSERT OR UPDATE OR DELETE ON ai_outputs
    FOR EACH ROW EXECUTE FUNCTION ai_outputs_guard();

-- AI-produced draft contracts with the current review state of the AI output that produced them.
CREATE VIEW ai_draft_contracts AS
SELECT cr.contract_type,
       cr.record_key,
       cr.payload->>'ai_output_id' AS ai_output_id,
       ao.status AS ai_output_status,
       ao.reviewed_by,
       ao.reviewed_at,
       cr.created_at
FROM contract_records cr
JOIN ai_outputs ao ON ao.output_id = cr.payload->>'ai_output_id';
