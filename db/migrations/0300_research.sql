-- Engine 03 - Market Research: research knowledge base.
-- Validated contract payloads are kept in `payload` (JSONB); key fields are columns for search.
-- Experiments, runs, metrics, findings, critiques and transitions are append-only (retained
-- forever, including failed / rejected / inconclusive work). Only questions and hypotheses have
-- a mutable lifecycle status, and every change is recorded in research_transitions.

CREATE TABLE research_questions (
    question_id    TEXT PRIMARY KEY,
    title          TEXT NOT NULL,
    description    TEXT NOT NULL,
    observation    TEXT,
    status         TEXT NOT NULL CHECK (status IN ('open', 'in_progress', 'answered', 'abandoned')),
    priority       TEXT NOT NULL CHECK (priority IN ('low', 'medium', 'high')),
    tags           TEXT[] NOT NULL DEFAULT '{}',
    origin         TEXT NOT NULL CHECK (origin IN ('human', 'ai', 'system')),
    ai_output_id   TEXT,
    review_status  TEXT NOT NULL CHECK (review_status IN ('draft', 'reviewed', 'accepted', 'rejected')),
    payload        JSONB NOT NULL,                   -- ResearchQuestion contract (current state)
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (origin <> 'ai' OR ai_output_id IS NOT NULL)
);
CREATE INDEX research_questions_tags ON research_questions USING GIN (tags);

CREATE TABLE hypotheses (
    hypothesis_id  TEXT PRIMARY KEY,
    question_id    TEXT NOT NULL REFERENCES research_questions(question_id),
    statement      TEXT NOT NULL,
    stage          TEXT NOT NULL CHECK (stage IN ('proposed', 'experiment_defined', 'evaluated',
                       'critiqued', 'accepted', 'rejected', 'inconclusive')),
    status         TEXT NOT NULL CHECK (status IN ('proposed', 'testing', 'accepted', 'rejected', 'inconclusive')),
    origin         TEXT NOT NULL CHECK (origin IN ('human', 'ai', 'system')),
    ai_output_id   TEXT,
    review_status  TEXT NOT NULL CHECK (review_status IN ('draft', 'reviewed', 'accepted', 'rejected')),
    expected_direction TEXT NOT NULL CHECK (expected_direction IN ('positive', 'negative', 'two_sided')),
    feature_refs   TEXT[] NOT NULL DEFAULT '{}',
    tags           TEXT[] NOT NULL DEFAULT '{}',
    payload        JSONB NOT NULL,                   -- Hypothesis contract (current state)
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (origin <> 'ai' OR ai_output_id IS NOT NULL)
);
CREATE INDEX hypotheses_question ON hypotheses (question_id);
CREATE INDEX hypotheses_features ON hypotheses USING GIN (feature_refs);

-- Immutable experiment definitions (pre-registration). A changed definition is a new experiment.
CREATE TABLE experiments (
    experiment_id    TEXT PRIMARY KEY,
    hypothesis_id    TEXT NOT NULL REFERENCES hypotheses(hypothesis_id),
    method           TEXT NOT NULL,
    symbol           TEXT NOT NULL,
    market_type      TEXT NOT NULL,
    timeframe        TEXT NOT NULL,
    time_start       TIMESTAMPTZ NOT NULL,
    time_end         TIMESTAMPTZ NOT NULL,
    feature_refs     TEXT[] NOT NULL DEFAULT '{}',
    definition_hash  TEXT NOT NULL CHECK (definition_hash ~ '^[0-9a-f]{64}$'),
    payload          JSONB NOT NULL,                 -- ExperimentDefinition contract
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX experiments_hypothesis ON experiments (hypothesis_id, created_at);
CREATE INDEX experiments_features ON experiments USING GIN (feature_refs);

-- One row per run attempt; a run is inserted as 'running' and finished exactly once.
CREATE TABLE experiment_runs (
    run_id          TEXT PRIMARY KEY,
    experiment_id   TEXT NOT NULL REFERENCES experiments(experiment_id),
    result_id       TEXT UNIQUE,
    status          TEXT NOT NULL CHECK (status IN ('running', 'completed', 'failed')),
    started_at      TIMESTAMPTZ NOT NULL,
    finished_at     TIMESTAMPTZ,
    duration_ms     BIGINT,
    code_commit     TEXT,
    random_seed     BIGINT,
    dataset_hashes  TEXT[] NOT NULL DEFAULT '{}',
    sample_size     INTEGER,
    results_hash    TEXT,                            -- sha256 of tests+metrics (reproducibility)
    error           TEXT,
    payload         JSONB,                           -- ExperimentResult contract (when finished)
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (status = 'running' OR (finished_at IS NOT NULL AND payload IS NOT NULL AND result_id IS NOT NULL)),
    CHECK (status <> 'failed' OR error IS NOT NULL)
);
CREATE INDEX experiment_runs_experiment ON experiment_runs (experiment_id, started_at);

CREATE TABLE experiment_metrics (
    run_id        TEXT NOT NULL REFERENCES experiment_runs(run_id),
    metric        TEXT NOT NULL,
    horizon_bars  INTEGER NOT NULL DEFAULT 0,        -- 0 = not horizon specific
    grp           TEXT NOT NULL DEFAULT '',          -- '' = overall, else e.g. 'year=2024'
    value         DOUBLE PRECISION,                  -- NULL = not computable (never filled)
    PRIMARY KEY (run_id, metric, horizon_bars, grp)
);

CREATE TABLE research_critiques (
    critique_id    TEXT PRIMARY KEY,
    target_type    TEXT NOT NULL CHECK (target_type IN ('hypothesis', 'experiment', 'result', 'finding', 'strategy')),
    target_id      TEXT NOT NULL,
    critic         TEXT NOT NULL CHECK (critic IN ('deterministic', 'ai', 'human')),
    overall        TEXT NOT NULL CHECK (overall IN ('no_blocking_issues', 'needs_revision', 'blocking')),
    blocking_count INTEGER NOT NULL CHECK (blocking_count >= 0),
    review_status  TEXT NOT NULL CHECK (review_status IN ('draft', 'reviewed', 'accepted', 'rejected')),
    ai_output_id   TEXT,
    payload        JSONB NOT NULL,                   -- ResearchCritique contract
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (critic <> 'ai' OR ai_output_id IS NOT NULL)
);
CREATE INDEX research_critiques_target ON research_critiques (target_type, target_id, created_at);

CREATE TABLE research_findings (
    finding_id      TEXT PRIMARY KEY,
    hypothesis_id   TEXT NOT NULL REFERENCES hypotheses(hypothesis_id),
    conclusion      TEXT NOT NULL CHECK (conclusion IN ('accepted', 'rejected', 'inconclusive')),
    evidence_type   TEXT NOT NULL CHECK (evidence_type IN ('correlational', 'quasi_experimental')),
    decided_by_type TEXT NOT NULL CHECK (decided_by_type IN ('human', 'rule')),
    decided_by_id   TEXT NOT NULL,
    result_ids      TEXT[] NOT NULL,
    critique_ids    TEXT[] NOT NULL DEFAULT '{}',
    review_status   TEXT NOT NULL,
    payload         JSONB NOT NULL,                  -- ResearchFinding contract
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX research_findings_hypothesis ON research_findings (hypothesis_id, created_at);

CREATE TABLE research_artifacts (
    artifact_id   TEXT PRIMARY KEY,
    owner_type    TEXT NOT NULL CHECK (owner_type IN ('question', 'hypothesis', 'experiment', 'run', 'finding', 'critique')),
    owner_id      TEXT NOT NULL,
    kind          TEXT NOT NULL,                     -- e.g. 'report_markdown', 'event_table'
    media_type    TEXT NOT NULL,
    content       TEXT NOT NULL,
    content_hash  TEXT NOT NULL CHECK (content_hash ~ '^[0-9a-f]{64}$'),
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX research_artifacts_owner ON research_artifacts (owner_type, owner_id, created_at);

-- Lifecycle history of questions and hypotheses (who moved what, when and why).
CREATE TABLE research_transitions (
    transition_id BIGSERIAL PRIMARY KEY,
    entity_type   TEXT NOT NULL CHECK (entity_type IN ('question', 'hypothesis')),
    entity_id     TEXT NOT NULL,
    from_state    TEXT,
    to_state      TEXT NOT NULL,
    actor_type    TEXT NOT NULL CHECK (actor_type IN ('human', 'system', 'ai')),
    actor_id      TEXT NOT NULL,
    reason        TEXT,
    occurred_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX research_transitions_entity ON research_transitions (entity_type, entity_id, occurred_at);

-- Retention: nothing in the knowledge base is ever deleted; definitions/results/decisions are
-- immutable. A run may only move running -> completed/failed once.
CREATE FUNCTION research_runs_finish_once() RETURNS trigger AS $$
BEGIN
    IF OLD.status <> 'running' THEN
        RAISE EXCEPTION 'experiment run % is already finished (immutable)', OLD.run_id;
    END IF;
    IF NEW.run_id <> OLD.run_id OR NEW.experiment_id <> OLD.experiment_id
       OR NEW.started_at <> OLD.started_at THEN
        RAISE EXCEPTION 'experiment run identity is immutable';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER experiment_runs_finish_once BEFORE UPDATE ON experiment_runs
    FOR EACH ROW EXECUTE FUNCTION research_runs_finish_once();
CREATE TRIGGER experiment_runs_no_delete BEFORE DELETE ON experiment_runs
    FOR EACH ROW EXECUTE FUNCTION forbid_mutation();
CREATE TRIGGER experiments_append_only BEFORE UPDATE OR DELETE ON experiments
    FOR EACH ROW EXECUTE FUNCTION forbid_mutation();
CREATE TRIGGER experiment_metrics_append_only BEFORE UPDATE OR DELETE ON experiment_metrics
    FOR EACH ROW EXECUTE FUNCTION forbid_mutation();
CREATE TRIGGER research_findings_append_only BEFORE UPDATE OR DELETE ON research_findings
    FOR EACH ROW EXECUTE FUNCTION forbid_mutation();
CREATE TRIGGER research_critiques_append_only BEFORE UPDATE OR DELETE ON research_critiques
    FOR EACH ROW EXECUTE FUNCTION forbid_mutation();
CREATE TRIGGER research_artifacts_append_only BEFORE UPDATE OR DELETE ON research_artifacts
    FOR EACH ROW EXECUTE FUNCTION forbid_mutation();
CREATE TRIGGER research_transitions_append_only BEFORE UPDATE OR DELETE ON research_transitions
    FOR EACH ROW EXECUTE FUNCTION forbid_mutation();
CREATE TRIGGER research_questions_no_delete BEFORE DELETE ON research_questions
    FOR EACH ROW EXECUTE FUNCTION forbid_mutation();
CREATE TRIGGER hypotheses_no_delete BEFORE DELETE ON hypotheses
    FOR EACH ROW EXECUTE FUNCTION forbid_mutation();
