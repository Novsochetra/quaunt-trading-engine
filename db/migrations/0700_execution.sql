-- Engine 07 - Execution & Continuous Learning: trade journal (sessions, execution requests,
-- orders, fills, funding, positions, equity, trade outcomes, events, health reports) and the
-- simulated paper venue's own ledger (kept separate so reconciliation compares two independent
-- states).
--
-- Non-bypassable rules enforced HERE (not only in code):
-- * an execution request references a persisted RiskAssessment about that very request, with
--   the same decision, evaluated against the request's TradingPermission;
-- * an order can only exist for an APPROVED request whose TradingPermission (Engine 06
--   trading_permissions, migration 0620) exists for the order's mode and exact strategy version
--   and has no revocation row (no order without permission + risk approval);
-- * paper and live are separated by composite (id, mode) foreign keys: an order's mode equals
--   its request's mode equals its session's mode;
-- * order status changes follow the state machine; terminal states are final;
-- * journal tables are append-only except orders (status) and sessions (status / cursor).

-- One paper (or live) trading account running one exact strategy version.
CREATE TABLE execution_sessions (
    session_id          TEXT PRIMARY KEY,
    strategy_id         TEXT NOT NULL,
    strategy_version    TEXT NOT NULL,
    mode                TEXT NOT NULL CHECK (mode IN ('paper', 'live')),
    kind                TEXT NOT NULL CHECK (kind IN ('replay', 'forward')),
    instrument_id       TEXT NOT NULL REFERENCES instruments(instrument_id),
    timeframe           TEXT NOT NULL,
    venue_account_id    TEXT NOT NULL,
    initial_capital     NUMERIC NOT NULL CHECK (initial_capital > 0),
    latency_ms          INTEGER NOT NULL CHECK (latency_ms >= 0),
    params_hash         TEXT NOT NULL,
    config              JSONB NOT NULL,             -- costs, instrument spec, window, label
    window_start        TIMESTAMPTZ,
    window_end          TIMESTAMPTZ,
    status              TEXT NOT NULL CHECK (status IN ('active', 'halted', 'completed')),
    halt_reason         TEXT,
    last_bar_close_time TIMESTAMPTZ,                -- cycle cursor (last fully processed bar)
    created_by          TEXT NOT NULL,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (session_id, mode),
    FOREIGN KEY (strategy_id, strategy_version) REFERENCES strategy_versions(strategy_id, version),
    CHECK (status <> 'halted' OR halt_reason IS NOT NULL),
    CHECK (kind = 'forward' OR mode = 'paper')      -- historical replay is paper only
);

-- Every ExecutionRequest the engine built, approved or rejected by the risk guard.
CREATE TABLE execution_requests (
    request_id          TEXT PRIMARY KEY,
    session_id          TEXT NOT NULL,
    mode                TEXT NOT NULL CHECK (mode IN ('paper', 'live')),
    idempotency_key     TEXT NOT NULL UNIQUE,        -- = client order id of the order
    signal_id           TEXT NOT NULL,
    strategy_id         TEXT NOT NULL,
    strategy_version    TEXT NOT NULL,
    permission_id       TEXT NOT NULL,
    purpose             TEXT NOT NULL CHECK (purpose IN ('entry', 'exit')),
    side                TEXT NOT NULL CHECK (side IN ('buy', 'sell')),
    quantity            NUMERIC NOT NULL CHECK (quantity > 0),
    reduce_only         BOOLEAN NOT NULL,
    decision_price      NUMERIC NOT NULL CHECK (decision_price > 0),  -- mark at decision (arrival price)
    stop_loss_price     NUMERIC,
    stop_distance       NUMERIC,
    regime_label        TEXT,
    reason              TEXT NOT NULL,               -- 'signal' | 'max_holding' | ...
    risk_assessment_id  TEXT NOT NULL REFERENCES risk_assessments(assessment_id),
    decision            TEXT NOT NULL CHECK (decision IN ('approve', 'reject')),
    payload             JSONB NOT NULL,              -- ExecutionRequest contract
    created_at          TIMESTAMPTZ NOT NULL,
    recorded_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (request_id, mode),
    FOREIGN KEY (session_id, mode) REFERENCES execution_sessions(session_id, mode)
);
CREATE INDEX execution_requests_session ON execution_requests (session_id, created_at);

CREATE FUNCTION execution_request_matches_assessment() RETURNS trigger AS $$
DECLARE
    a RECORD;
BEGIN
    SELECT subject_type, subject_id, decision, payload INTO a
      FROM risk_assessments WHERE assessment_id = NEW.risk_assessment_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'execution request %: risk assessment % not found', NEW.request_id, NEW.risk_assessment_id;
    END IF;
    IF a.subject_type <> 'execution_request' OR a.subject_id <> NEW.request_id THEN
        RAISE EXCEPTION 'execution request %: assessment % is about %', NEW.request_id, NEW.risk_assessment_id, a.subject_id;
    END IF;
    IF a.decision <> NEW.decision THEN
        RAISE EXCEPTION 'execution request %: decision % differs from assessment %', NEW.request_id, NEW.decision, a.decision;
    END IF;
    IF NOT (a.payload -> 'provenance' -> 'sources') @> jsonb_build_array(
            jsonb_build_object('ref', 'TradingPermission:' || NEW.permission_id)) THEN
        RAISE EXCEPTION 'execution request %: assessment was not evaluated against permission %', NEW.request_id, NEW.permission_id;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER execution_requests_check BEFORE INSERT ON execution_requests
    FOR EACH ROW EXECUTE FUNCTION execution_request_matches_assessment();
CREATE TRIGGER execution_requests_append_only BEFORE UPDATE OR DELETE ON execution_requests
    FOR EACH ROW EXECUTE FUNCTION forbid_mutation();

-- Orders (current state; every transition is also an execution_events row).
CREATE TABLE orders (
    order_id            TEXT PRIMARY KEY,
    client_order_id     TEXT NOT NULL UNIQUE,        -- idempotency key at the venue
    request_id          TEXT NOT NULL,
    session_id          TEXT NOT NULL,
    mode                TEXT NOT NULL CHECK (mode IN ('paper', 'live')),
    parent_order_id     TEXT REFERENCES orders(order_id),
    purpose             TEXT NOT NULL CHECK (purpose IN ('entry', 'exit', 'stop_loss', 'take_profit')),
    side                TEXT NOT NULL CHECK (side IN ('buy', 'sell')),
    order_type          TEXT NOT NULL CHECK (order_type IN ('market', 'limit', 'stop_market')),
    quantity            NUMERIC NOT NULL CHECK (quantity > 0),
    limit_price         NUMERIC,
    stop_price          NUMERIC,
    reduce_only         BOOLEAN NOT NULL,
    status              TEXT NOT NULL CHECK (status IN ('new', 'submitted', 'partially_filled', 'filled', 'cancelled', 'rejected', 'expired')),
    filled_quantity     NUMERIC NOT NULL DEFAULT 0 CHECK (filled_quantity >= 0),
    avg_fill_price      NUMERIC,
    exchange_order_id   TEXT,
    reject_reason       TEXT,
    submit_attempts     INTEGER NOT NULL DEFAULT 0 CHECK (submit_attempts >= 0),
    submitted_at        TIMESTAMPTZ,
    created_at          TIMESTAMPTZ NOT NULL,
    updated_at          TIMESTAMPTZ NOT NULL,
    UNIQUE (order_id, mode),
    UNIQUE (request_id, purpose),
    FOREIGN KEY (request_id, mode) REFERENCES execution_requests(request_id, mode),
    FOREIGN KEY (session_id, mode) REFERENCES execution_sessions(session_id, mode),
    CHECK (filled_quantity <= quantity),
    CHECK ((purpose IN ('stop_loss', 'take_profit')) = (parent_order_id IS NOT NULL))
);
CREATE INDEX orders_session_status ON orders (session_id, status);

CREATE FUNCTION orders_require_permission_and_approval() RETURNS trigger AS $$
DECLARE
    r RECORD;
BEGIN
    SELECT q.decision, q.mode, q.permission_id, q.strategy_id, q.strategy_version, q.session_id
      INTO r FROM execution_requests q WHERE q.request_id = NEW.request_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'order %: execution request % not found', NEW.order_id, NEW.request_id;
    END IF;
    IF r.decision <> 'approve' THEN
        RAISE EXCEPTION 'order %: request % was not approved by the risk guard', NEW.order_id, NEW.request_id;
    END IF;
    IF r.session_id <> NEW.session_id THEN
        RAISE EXCEPTION 'order %: session differs from its request', NEW.order_id;
    END IF;
    -- Orders the engine originates need a live (unrevoked) permission of the same mode and
    -- exact strategy version (Engine 06 tables: grant + append-only revocations). Venue-created
    -- protective children (parent_order_id set) inherit their parent's authorisation: they must
    -- always be journaled, even after a revocation, since they only reduce exposure.
    IF NEW.parent_order_id IS NULL AND NOT EXISTS (
        SELECT 1 FROM trading_permissions p
         WHERE p.permission_id = r.permission_id
           AND p.mode = NEW.mode
           AND p.strategy_id = r.strategy_id
           AND p.version = r.strategy_version
           AND NOT EXISTS (SELECT 1 FROM trading_permission_revocations v
                            WHERE v.permission_id = p.permission_id)
    ) THEN
        RAISE EXCEPTION 'order %: no valid % TradingPermission % for %@%', NEW.order_id, NEW.mode, r.permission_id, r.strategy_id, r.strategy_version;
    END IF;
    IF NEW.status NOT IN ('new', 'submitted') THEN
        RAISE EXCEPTION 'order %: must be created as new or submitted (got %)', NEW.order_id, NEW.status;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE FUNCTION orders_state_machine() RETURNS trigger AS $$
BEGIN
    IF NEW.order_id <> OLD.order_id OR NEW.client_order_id <> OLD.client_order_id
       OR NEW.request_id <> OLD.request_id OR NEW.mode <> OLD.mode OR NEW.side <> OLD.side
       OR NEW.quantity <> OLD.quantity OR NEW.purpose <> OLD.purpose
       OR NEW.order_type <> OLD.order_type OR NEW.session_id <> OLD.session_id THEN
        RAISE EXCEPTION 'order %: identity columns are immutable', OLD.order_id;
    END IF;
    IF NEW.filled_quantity < OLD.filled_quantity THEN
        RAISE EXCEPTION 'order %: filled quantity cannot decrease', OLD.order_id;
    END IF;
    IF OLD.status IN ('filled', 'cancelled', 'rejected', 'expired') THEN
        RAISE EXCEPTION 'order %: terminal status % is final', OLD.order_id, OLD.status;
    END IF;
    IF NOT (
        (OLD.status = 'new' AND NEW.status IN ('new', 'submitted', 'rejected', 'cancelled', 'expired'))
        OR (OLD.status = 'submitted' AND NEW.status IN ('submitted', 'partially_filled', 'filled', 'cancelled', 'rejected', 'expired'))
        OR (OLD.status = 'partially_filled' AND NEW.status IN ('partially_filled', 'filled', 'cancelled', 'expired'))
    ) THEN
        RAISE EXCEPTION 'order %: invalid transition % -> %', OLD.order_id, OLD.status, NEW.status;
    END IF;
    IF NEW.status = 'filled' AND NEW.filled_quantity <= 0 THEN
        RAISE EXCEPTION 'order %: filled with zero quantity', OLD.order_id;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER orders_insert_check BEFORE INSERT ON orders
    FOR EACH ROW EXECUTE FUNCTION orders_require_permission_and_approval();
CREATE TRIGGER orders_update_check BEFORE UPDATE ON orders
    FOR EACH ROW EXECUTE FUNCTION orders_state_machine();
CREATE TRIGGER orders_no_delete BEFORE DELETE ON orders
    FOR EACH ROW EXECUTE FUNCTION forbid_mutation();

-- Executions reported by the venue (append-only). sequence = venue ordering of events.
CREATE TABLE fills (
    fill_id           TEXT PRIMARY KEY,
    order_id          TEXT NOT NULL,
    session_id        TEXT NOT NULL,
    mode              TEXT NOT NULL CHECK (mode IN ('paper', 'live')),
    venue_fill_id     TEXT NOT NULL,
    sequence          BIGINT NOT NULL,
    side              TEXT NOT NULL CHECK (side IN ('buy', 'sell')),
    quantity          NUMERIC NOT NULL CHECK (quantity > 0),
    price             NUMERIC NOT NULL CHECK (price > 0),
    reference_price   NUMERIC NOT NULL CHECK (reference_price > 0),
    fee               NUMERIC NOT NULL,
    fee_asset         TEXT NOT NULL,
    liquidity         TEXT NOT NULL CHECK (liquidity IN ('maker', 'taker')),
    slippage_cost     NUMERIC NOT NULL CHECK (slippage_cost >= 0),
    slippage_bps      DOUBLE PRECISION NOT NULL,
    filled_at         TIMESTAMPTZ NOT NULL,
    recorded_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (session_id, venue_fill_id),
    FOREIGN KEY (order_id, mode) REFERENCES orders(order_id, mode)
);
CREATE INDEX fills_session_seq ON fills (session_id, sequence);
CREATE TRIGGER fills_append_only BEFORE UPDATE OR DELETE ON fills
    FOR EACH ROW EXECUTE FUNCTION forbid_mutation();

-- Funding settled on the position at real funding timestamps (paid > 0, received < 0).
CREATE TABLE funding_payments (
    session_id     TEXT NOT NULL REFERENCES execution_sessions(session_id),
    funding_time   TIMESTAMPTZ NOT NULL,
    sequence       BIGINT NOT NULL,
    rate           NUMERIC NOT NULL,
    position_qty   NUMERIC NOT NULL,
    price          NUMERIC NOT NULL,
    amount_quote   NUMERIC NOT NULL,
    recorded_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (session_id, funding_time)
);
CREATE TRIGGER funding_payments_append_only BEFORE UPDATE OR DELETE ON funding_payments
    FOR EACH ROW EXECUTE FUNCTION forbid_mutation();

-- Position snapshots after each reconciliation (PositionSnapshot contract).
CREATE TABLE positions (
    snapshot_id          TEXT PRIMARY KEY,
    session_id           TEXT NOT NULL,
    mode                 TEXT NOT NULL CHECK (mode IN ('paper', 'live')),
    instrument_id        TEXT NOT NULL REFERENCES instruments(instrument_id),
    quantity             NUMERIC NOT NULL,
    venue_quantity       NUMERIC,
    avg_entry_price      NUMERIC,
    mark_price           NUMERIC,
    reconciled           BOOLEAN NOT NULL,
    reconciliation_diff  TEXT,
    as_of                TIMESTAMPTZ NOT NULL,
    payload              JSONB NOT NULL,
    recorded_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    FOREIGN KEY (session_id, mode) REFERENCES execution_sessions(session_id, mode),
    CHECK (reconciled OR reconciliation_diff IS NOT NULL)
);
CREATE INDEX positions_session_asof ON positions (session_id, as_of DESC);
CREATE TRIGGER positions_append_only BEFORE UPDATE OR DELETE ON positions
    FOR EACH ROW EXECUTE FUNCTION forbid_mutation();

-- Mark-to-market account equity at every processed bar close (feeds monitors / health).
CREATE TABLE execution_equity (
    session_id      TEXT NOT NULL REFERENCES execution_sessions(session_id),
    bar_open_time   TIMESTAMPTZ NOT NULL,
    bar_close_time  TIMESTAMPTZ NOT NULL,
    mark_price      NUMERIC NOT NULL,
    equity          NUMERIC NOT NULL,
    cash            NUMERIC NOT NULL,
    position        NUMERIC NOT NULL,
    in_market       BOOLEAN NOT NULL,
    fees_cum        NUMERIC NOT NULL,
    slippage_cum    NUMERIC NOT NULL,
    funding_cum     NUMERIC NOT NULL,
    traded_notional_cum NUMERIC NOT NULL,
    recorded_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (session_id, bar_close_time)
);
CREATE TRIGGER execution_equity_append_only BEFORE UPDATE OR DELETE ON execution_equity
    FOR EACH ROW EXECUTE FUNCTION forbid_mutation();

CREATE TABLE trade_outcomes (
    outcome_id        TEXT PRIMARY KEY,
    session_id        TEXT NOT NULL,
    mode              TEXT NOT NULL CHECK (mode IN ('paper', 'live')),
    strategy_id       TEXT NOT NULL,
    strategy_version  TEXT NOT NULL,
    direction         TEXT NOT NULL CHECK (direction IN ('long', 'short')),
    entry_time        TIMESTAMPTZ NOT NULL,
    exit_time         TIMESTAMPTZ NOT NULL,
    net_pnl_quote     NUMERIC NOT NULL,
    exit_reason       TEXT NOT NULL,
    payload           JSONB NOT NULL,               -- TradeOutcome contract
    recorded_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    FOREIGN KEY (session_id, mode) REFERENCES execution_sessions(session_id, mode)
);
CREATE INDEX trade_outcomes_strategy ON trade_outcomes (strategy_id, strategy_version, mode, exit_time);
CREATE TRIGGER trade_outcomes_append_only BEFORE UPDATE OR DELETE ON trade_outcomes
    FOR EACH ROW EXECUTE FUNCTION forbid_mutation();

-- Workflow trace: every cycle step decision, order transition, reconciliation, halt.
CREATE TABLE execution_events (
    event_id        BIGSERIAL PRIMARY KEY,
    session_id      TEXT REFERENCES execution_sessions(session_id),
    event_type      TEXT NOT NULL,
    severity        TEXT NOT NULL CHECK (severity IN ('info', 'warning', 'critical')),
    bar_close_time  TIMESTAMPTZ,
    subject_id      TEXT,
    details         JSONB NOT NULL DEFAULT '{}'::jsonb,
    occurred_at     TIMESTAMPTZ NOT NULL,
    recorded_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX execution_events_session ON execution_events (session_id, event_id);
CREATE TRIGGER execution_events_append_only BEFORE UPDATE OR DELETE ON execution_events
    FOR EACH ROW EXECUTE FUNCTION forbid_mutation();

CREATE TABLE strategy_health_reports (
    report_id          TEXT PRIMARY KEY,
    session_id         TEXT REFERENCES execution_sessions(session_id),
    strategy_id        TEXT NOT NULL,
    strategy_version   TEXT NOT NULL,
    mode               TEXT NOT NULL CHECK (mode IN ('paper', 'live')),
    period_start       TIMESTAMPTZ NOT NULL,
    period_end         TIMESTAMPTZ NOT NULL,
    status             TEXT NOT NULL CHECK (status IN ('healthy', 'watch', 'degraded', 'halted')),
    recommended_action TEXT NOT NULL CHECK (recommended_action IN ('none', 'investigate', 'pause', 'retire')),
    payload            JSONB NOT NULL,               -- StrategyHealthReport contract
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX strategy_health_reports_strategy ON strategy_health_reports (strategy_id, strategy_version, mode, period_end);
CREATE TRIGGER strategy_health_reports_append_only BEFORE UPDATE OR DELETE ON strategy_health_reports
    FOR EACH ROW EXECUTE FUNCTION forbid_mutation();

-- The simulated paper venue's own append-only ledger (it plays the exchange: accepted orders,
-- fills, cancellations, funding, processed bars). Not referenced by the journal on purpose.
CREATE TABLE paper_venue_ledger (
    seq              BIGSERIAL PRIMARY KEY,
    account_id       TEXT NOT NULL,
    event_type       TEXT NOT NULL CHECK (event_type IN ('order_accepted', 'order_rejected', 'order_terminated', 'fill', 'funding', 'bar')),
    client_order_id  TEXT,
    event_time       TIMESTAMPTZ NOT NULL,
    payload          JSONB NOT NULL,
    recorded_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK ((event_type IN ('funding', 'bar')) = (client_order_id IS NULL))
);
CREATE UNIQUE INDEX paper_venue_order_once ON paper_venue_ledger (account_id, client_order_id)
    WHERE event_type IN ('order_accepted', 'order_rejected');
CREATE UNIQUE INDEX paper_venue_terminate_once ON paper_venue_ledger (account_id, client_order_id)
    WHERE event_type = 'order_terminated';
CREATE UNIQUE INDEX paper_venue_fill_once ON paper_venue_ledger (account_id, client_order_id)
    WHERE event_type = 'fill';
CREATE UNIQUE INDEX paper_venue_bar_once ON paper_venue_ledger (account_id, event_time)
    WHERE event_type = 'bar';
CREATE UNIQUE INDEX paper_venue_funding_once ON paper_venue_ledger (account_id, event_time)
    WHERE event_type = 'funding';
CREATE INDEX paper_venue_account ON paper_venue_ledger (account_id, seq);
CREATE TRIGGER paper_venue_ledger_append_only BEFORE UPDATE OR DELETE ON paper_venue_ledger
    FOR EACH ROW EXECUTE FUNCTION forbid_mutation();
