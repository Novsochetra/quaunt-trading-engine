-- Engine 06 (risk core): versioned immutable risk policies, persistent kill switch transitions,
-- and every pre-trade RiskAssessment. All three tables are append-only (forbid_mutation from
-- 0001_foundation). Every write is also recorded in audit_logs by quantlab.risk.store.

-- One row per immutable policy version. A change is always a new version; only humans create.
CREATE TABLE risk_policies (
    policy_id        TEXT NOT NULL CHECK (policy_id ~ '^[a-z0-9][a-z0-9_.-]{0,99}$'),
    version          INTEGER NOT NULL CHECK (version >= 1),
    limits           JSONB NOT NULL,              -- RiskLimits.to_json(); decimals as strings
    limits_hash      TEXT NOT NULL CHECK (limits_hash ~ '^[0-9a-f]{64}$'),
    created_by_type  TEXT NOT NULL CHECK (created_by_type = 'human'),
    created_by_id    TEXT NOT NULL CHECK (length(created_by_id) > 0),
    created_at       TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (policy_id, version)
);

CREATE TRIGGER risk_policies_append_only BEFORE UPDATE OR DELETE ON risk_policies
    FOR EACH ROW EXECUTE FUNCTION forbid_mutation();

-- Kill switch state history. The current state is the latest row (no rows = never engaged).
-- Disengaging requires a human actor (enforced here and in code). The file
-- <data_dir>/KILL_SWITCH overrides this table (engaged while present).
CREATE TABLE risk_kill_switch (
    transition_id  BIGSERIAL PRIMARY KEY,
    engaged        BOOLEAN NOT NULL,
    reason         TEXT NOT NULL CHECK (length(btrim(reason)) > 0),
    actor_type     TEXT NOT NULL CHECK (actor_type IN ('human', 'system', 'ai')),
    actor_id       TEXT NOT NULL CHECK (length(actor_id) > 0),
    changed_at     TIMESTAMPTZ NOT NULL,
    CHECK (engaged OR actor_type = 'human')
);

CREATE TRIGGER risk_kill_switch_append_only BEFORE UPDATE OR DELETE ON risk_kill_switch
    FOR EACH ROW EXECUTE FUNCTION forbid_mutation();

-- Every pre-trade risk assessment (full contract payload also in contract_records).
CREATE TABLE risk_assessments (
    assessment_id   TEXT PRIMARY KEY,
    subject_type    TEXT NOT NULL CHECK (subject_type IN ('execution_request', 'strategy', 'portfolio')),
    subject_id      TEXT NOT NULL,
    policy_id       TEXT NOT NULL,
    policy_version  INTEGER NOT NULL,
    decision        TEXT NOT NULL CHECK (decision IN ('approve', 'reject')),
    failed_checks   TEXT[] NOT NULL,
    evaluated_at    TIMESTAMPTZ NOT NULL,
    payload         JSONB NOT NULL,               -- RiskAssessment contract
    payload_hash    TEXT NOT NULL,
    recorded_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    FOREIGN KEY (policy_id, policy_version) REFERENCES risk_policies (policy_id, version),
    CHECK ((decision = 'approve') = (cardinality(failed_checks) = 0))
);
CREATE INDEX risk_assessments_subject ON risk_assessments (subject_type, subject_id, evaluated_at DESC);

CREATE TRIGGER risk_assessments_append_only BEFORE UPDATE OR DELETE ON risk_assessments
    FOR EACH ROW EXECUTE FUNCTION forbid_mutation();
