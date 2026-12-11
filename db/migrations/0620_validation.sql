-- Engine 06 (validation half): validation runs + metrics, pre-declared IS/OOS splits, the
-- strategy promotion lifecycle (strategy_approvals), paper-trading evidence assessments and
-- trading permissions with append-only revocations. Every table is append-only
-- (forbid_mutation from 0001_foundation); all writes are audit-logged by quantlab.validation.
--
-- Rules enforced HERE as well as in code and in the StrategyApproval JSON schema:
--   * an AI actor can never approve (it may only pause);
--   * human_approval and controlled_live_eligible require a human approver;
--   * stages cannot be skipped; every approval names the exact strategy version and needs its
--     own passing evidence (a ValidationReport for that stage, or a passing paper-trading
--     assessment); terminal stages (rejected, retired) have no way out;
--   * live trading permissions only reference a human approval to controlled_live_eligible.

CREATE TABLE validation_splits (
    strategy_id   TEXT NOT NULL,
    version       TEXT NOT NULL,
    is_start      TIMESTAMPTZ NOT NULL,
    is_end        TIMESTAMPTZ NOT NULL,
    oos_start     TIMESTAMPTZ NOT NULL,
    oos_end       TIMESTAMPTZ NOT NULL,
    request_id    TEXT NOT NULL,
    declared_by   TEXT NOT NULL,
    declared_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (strategy_id, version),
    FOREIGN KEY (strategy_id, version) REFERENCES strategy_versions(strategy_id, version),
    CHECK (is_start < is_end AND is_end <= oos_start AND oos_start < oos_end)
);

CREATE TABLE validation_runs (
    report_id            TEXT PRIMARY KEY,
    request_id           TEXT NOT NULL,
    strategy_id          TEXT NOT NULL,
    version              TEXT NOT NULL,
    target_stage         TEXT NOT NULL CHECK (target_stage IN ('exploratory_backtest',
                             'methodology_review', 'out_of_sample_validation',
                             'walk_forward_validation', 'paper_trading')),
    status               TEXT NOT NULL CHECK (status IN ('completed', 'failed')),
    decision             TEXT CHECK (decision IN ('pass', 'fail', 'needs_more_research')),
    is_start             TIMESTAMPTZ NOT NULL,
    is_end               TIMESTAMPTZ NOT NULL,
    oos_start            TIMESTAMPTZ NOT NULL,
    oos_end              TIMESTAMPTZ NOT NULL,
    oos_evaluated        BOOLEAN NOT NULL,
    gate_policy_id       TEXT NOT NULL,
    gate_policy_version  INTEGER NOT NULL,
    gate_policy_hash     TEXT NOT NULL,
    gate_policy          JSONB NOT NULL,
    request              JSONB NOT NULL,            -- ValidationRequest contract payload
    report               JSONB,                     -- ValidationReport contract payload
    report_hash          TEXT,
    details              JSONB NOT NULL DEFAULT '{}'::jsonb,
    random_seed          BIGINT,
    code_commit          TEXT,
    error                TEXT,
    created_by           TEXT NOT NULL,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    FOREIGN KEY (strategy_id, version) REFERENCES strategy_versions(strategy_id, version),
    CHECK ((status = 'completed') = (decision IS NOT NULL AND report IS NOT NULL))
);
CREATE INDEX validation_runs_strategy ON validation_runs (strategy_id, version, created_at DESC);

CREATE TABLE validation_metrics (
    report_id  TEXT NOT NULL REFERENCES validation_runs(report_id),
    name       TEXT NOT NULL,                       -- e.g. 'oos.sharpe', 'wf.fold2.net_return'
    value      DOUBLE PRECISION,                    -- NULL = not measurable
    PRIMARY KEY (report_id, name)
);

CREATE TABLE paper_trading_assessments (
    assessment_id  TEXT PRIMARY KEY,
    strategy_id    TEXT NOT NULL,
    version        TEXT NOT NULL,
    paper_since    TIMESTAMPTZ NOT NULL,            -- decided_at of the paper_trading approval
    period_start   TIMESTAMPTZ,
    period_end     TIMESTAMPTZ,
    passed         BOOLEAN NOT NULL,
    gates          JSONB NOT NULL,
    evidence_refs  JSONB NOT NULL,                  -- TradeOutcome / StrategyHealthReport ids
    policy         JSONB NOT NULL,
    created_by     TEXT NOT NULL,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    FOREIGN KEY (strategy_id, version) REFERENCES strategy_versions(strategy_id, version)
);

CREATE TABLE strategy_approvals (
    approval_id          TEXT PRIMARY KEY,
    strategy_id          TEXT NOT NULL,
    version              TEXT NOT NULL,
    seq                  INTEGER NOT NULL CHECK (seq >= 1),
    stage_from           TEXT NOT NULL,
    stage_to             TEXT NOT NULL,
    decision             TEXT NOT NULL CHECK (decision IN ('approved', 'rejected', 'paused',
                             'returned_for_research')),
    validation_report_id TEXT REFERENCES validation_runs(report_id),
    paper_assessment_id  TEXT REFERENCES paper_trading_assessments(assessment_id),
    approver_type        TEXT NOT NULL CHECK (approver_type IN ('human', 'system', 'ai')),
    approver_id          TEXT NOT NULL CHECK (length(approver_id) > 0),
    reason               TEXT NOT NULL CHECK (length(btrim(reason)) > 0),
    decided_at           TIMESTAMPTZ NOT NULL,
    payload              JSONB NOT NULL,            -- StrategyApproval contract payload
    recorded_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (strategy_id, version, seq),
    FOREIGN KEY (strategy_id, version) REFERENCES strategy_versions(strategy_id, version),
    -- AI may only pause (it can never approve, reject, retire or return a strategy).
    CHECK (approver_type <> 'ai' OR decision = 'paused'),
    CHECK (NOT (approver_type = 'ai' AND decision = 'approved')),
    -- Human-only stages (mirrors the StrategyApproval schema rule for controlled_live_eligible).
    CHECK (stage_to <> 'controlled_live_eligible' OR approver_type = 'human'),
    CHECK (decision <> 'approved' OR stage_to <> 'human_approval' OR approver_type = 'human')
);
CREATE INDEX strategy_approvals_strategy ON strategy_approvals (strategy_id, version, seq DESC);

CREATE FUNCTION strategy_approval_transition() RETURNS trigger AS $$
DECLARE
    stages TEXT[] := ARRAY['research_candidate', 'exploratory_backtest', 'methodology_review',
                           'out_of_sample_validation', 'walk_forward_validation',
                           'paper_trading', 'human_approval', 'controlled_live_eligible'];
    prev RECORD;
    cur TEXT;
    next_seq INTEGER;
    pos INTEGER;
    rep RECORD;
    pa RECORD;
BEGIN
    PERFORM pg_advisory_xact_lock(hashtext('strategy_stage:' || NEW.strategy_id || '@' || NEW.version));
    SELECT stage_from, stage_to, seq INTO prev FROM strategy_approvals
        WHERE strategy_id = NEW.strategy_id AND version = NEW.version
        ORDER BY seq DESC LIMIT 1;
    IF FOUND THEN
        cur := prev.stage_to;
        next_seq := prev.seq + 1;
    ELSE
        cur := 'research_candidate';
        next_seq := 1;
    END IF;
    IF NEW.seq <> next_seq THEN
        RAISE EXCEPTION 'strategy_approvals: seq % expected % (concurrent or out-of-order decision)', NEW.seq, next_seq;
    END IF;
    IF NEW.stage_from <> cur THEN
        RAISE EXCEPTION 'strategy_approvals: stage_from % is not the current stage %', NEW.stage_from, cur;
    END IF;
    IF cur IN ('rejected', 'retired') THEN
        RAISE EXCEPTION 'strategy_approvals: % is terminal for %@%', cur, NEW.strategy_id, NEW.version;
    END IF;
    IF NEW.decision = 'rejected' AND NEW.stage_to NOT IN ('rejected', 'retired') THEN
        RAISE EXCEPTION 'strategy_approvals: a rejection goes to rejected or retired';
    END IF;
    IF NEW.decision = 'paused' AND (NEW.stage_to <> 'paused' OR cur IN ('paused', 'research_candidate')) THEN
        RAISE EXCEPTION 'strategy_approvals: pause goes to paused from an active stage';
    END IF;
    IF NEW.decision = 'returned_for_research' AND NEW.stage_to <> 'research_candidate' THEN
        RAISE EXCEPTION 'strategy_approvals: returned_for_research goes to research_candidate';
    END IF;
    IF NEW.decision = 'approved' THEN
        IF cur = 'paused' THEN
            IF NEW.stage_to <> prev.stage_from OR NEW.approver_type <> 'human' THEN
                RAISE EXCEPTION 'strategy_approvals: only a human resumes, to the stage paused from (%)', prev.stage_from;
            END IF;
        ELSE
            pos := array_position(stages, cur);
            IF pos IS NULL OR pos >= array_length(stages, 1) OR NEW.stage_to <> stages[pos + 1] THEN
                RAISE EXCEPTION 'strategy_approvals: % -> % skips or reverses stages', cur, NEW.stage_to;
            END IF;
            IF NEW.stage_to IN ('exploratory_backtest', 'methodology_review',
                                'out_of_sample_validation', 'walk_forward_validation',
                                'paper_trading') THEN
                SELECT strategy_id, version, target_stage, status, decision INTO rep
                    FROM validation_runs WHERE report_id = NEW.validation_report_id;
                IF NOT FOUND OR rep.strategy_id <> NEW.strategy_id OR rep.version <> NEW.version
                   OR rep.target_stage <> NEW.stage_to OR rep.status <> 'completed'
                   OR rep.decision <> 'pass' THEN
                    RAISE EXCEPTION 'strategy_approvals: % needs a passing ValidationReport for that stage and version', NEW.stage_to;
                END IF;
            END IF;
            IF NEW.stage_to IN ('human_approval', 'controlled_live_eligible') THEN
                SELECT strategy_id, version, passed INTO pa
                    FROM paper_trading_assessments WHERE assessment_id = NEW.paper_assessment_id;
                IF NOT FOUND OR pa.strategy_id <> NEW.strategy_id OR pa.version <> NEW.version
                   OR NOT pa.passed THEN
                    RAISE EXCEPTION 'strategy_approvals: % needs passing paper-trading evidence for this version', NEW.stage_to;
                END IF;
            END IF;
        END IF;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER strategy_approvals_transition BEFORE INSERT ON strategy_approvals
    FOR EACH ROW EXECUTE FUNCTION strategy_approval_transition();

CREATE TABLE trading_permissions (
    permission_id        TEXT PRIMARY KEY,
    strategy_id          TEXT NOT NULL,
    version              TEXT NOT NULL,
    mode                 TEXT NOT NULL CHECK (mode IN ('paper', 'live')),
    instrument_id        TEXT NOT NULL,
    approval_id          TEXT NOT NULL REFERENCES strategy_approvals(approval_id),
    risk_policy_id       TEXT NOT NULL,
    risk_policy_version  INTEGER NOT NULL,
    granted_at           TIMESTAMPTZ NOT NULL,
    expires_at           TIMESTAMPTZ,
    payload              JSONB NOT NULL,            -- TradingPermission contract as granted
    created_by           TEXT NOT NULL,
    recorded_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    FOREIGN KEY (strategy_id, version) REFERENCES strategy_versions(strategy_id, version),
    FOREIGN KEY (risk_policy_id, risk_policy_version) REFERENCES risk_policies(policy_id, version),
    CHECK (expires_at IS NULL OR expires_at > granted_at)
);
CREATE INDEX trading_permissions_strategy ON trading_permissions (strategy_id, version, mode);

CREATE FUNCTION trading_permission_approval_check() RETURNS trigger AS $$
DECLARE
    a RECORD;
BEGIN
    SELECT strategy_id, version, stage_to, decision, approver_type INTO a
        FROM strategy_approvals WHERE approval_id = NEW.approval_id;
    IF NOT FOUND OR a.strategy_id <> NEW.strategy_id OR a.version <> NEW.version
       OR a.decision <> 'approved' THEN
        RAISE EXCEPTION 'trading_permissions: approval % is not an approval of %@%', NEW.approval_id, NEW.strategy_id, NEW.version;
    END IF;
    IF NEW.mode = 'live' AND (a.stage_to <> 'controlled_live_eligible' OR a.approver_type <> 'human') THEN
        RAISE EXCEPTION 'trading_permissions: live requires a human approval to controlled_live_eligible';
    END IF;
    IF NEW.mode = 'paper' AND (a.stage_to NOT IN ('paper_trading', 'human_approval', 'controlled_live_eligible')
                               OR a.approver_type NOT IN ('human', 'system')) THEN
        RAISE EXCEPTION 'trading_permissions: paper requires an approval to paper_trading or later';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER trading_permissions_approval BEFORE INSERT ON trading_permissions
    FOR EACH ROW EXECUTE FUNCTION trading_permission_approval_check();

CREATE TABLE trading_permission_revocations (
    permission_id  TEXT PRIMARY KEY REFERENCES trading_permissions(permission_id),
    revoked_at     TIMESTAMPTZ NOT NULL,
    reason         TEXT NOT NULL CHECK (length(btrim(reason)) > 0),
    actor_type     TEXT NOT NULL CHECK (actor_type IN ('human', 'system', 'ai')),
    actor_id       TEXT NOT NULL CHECK (length(actor_id) > 0),
    recorded_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TRIGGER validation_splits_append_only BEFORE UPDATE OR DELETE ON validation_splits
    FOR EACH ROW EXECUTE FUNCTION forbid_mutation();
CREATE TRIGGER validation_runs_append_only BEFORE UPDATE OR DELETE ON validation_runs
    FOR EACH ROW EXECUTE FUNCTION forbid_mutation();
CREATE TRIGGER validation_metrics_append_only BEFORE UPDATE OR DELETE ON validation_metrics
    FOR EACH ROW EXECUTE FUNCTION forbid_mutation();
CREATE TRIGGER paper_trading_assessments_append_only BEFORE UPDATE OR DELETE ON paper_trading_assessments
    FOR EACH ROW EXECUTE FUNCTION forbid_mutation();
CREATE TRIGGER strategy_approvals_append_only BEFORE UPDATE OR DELETE ON strategy_approvals
    FOR EACH ROW EXECUTE FUNCTION forbid_mutation();
CREATE TRIGGER trading_permissions_append_only BEFORE UPDATE OR DELETE ON trading_permissions
    FOR EACH ROW EXECUTE FUNCTION forbid_mutation();
CREATE TRIGGER trading_permission_revocations_append_only BEFORE UPDATE OR DELETE ON trading_permission_revocations
    FOR EACH ROW EXECUTE FUNCTION forbid_mutation();
