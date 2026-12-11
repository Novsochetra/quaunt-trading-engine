-- Wind-down after revocation: a paused / rejected / retired strategy must always be able to
-- close its exposure. Reduce-only orders of a reduce-only, risk-approved request whose permission was granted for the exact mode and
-- strategy version may be journaled even after the permission was revoked; they still need an
-- APPROVED risk assessment (the deterministic risk guard independently verifies the order is
-- exposure-reducing, see quantlab.risk.guard.check_permission). New exposure still requires an
-- unrevoked permission.

CREATE OR REPLACE FUNCTION orders_require_permission_and_approval() RETURNS trigger AS $$
DECLARE
    r RECORD;
BEGIN
    SELECT q.decision, q.mode, q.permission_id, q.strategy_id, q.strategy_version, q.session_id,
           q.reduce_only AS request_reduce_only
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
           AND ((NEW.reduce_only AND r.request_reduce_only)
                OR NOT EXISTS (SELECT 1 FROM trading_permission_revocations v
                                WHERE v.permission_id = p.permission_id))
    ) THEN
        RAISE EXCEPTION 'order %: no valid (or, for reduce-only, no granted) % TradingPermission % for %@%', NEW.order_id, NEW.mode, r.permission_id, r.strategy_id, r.strategy_version;
    END IF;
    IF NEW.status NOT IN ('new', 'submitted') THEN
        RAISE EXCEPTION 'order %: must be created as new or submitted (got %)', NEW.order_id, NEW.status;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
