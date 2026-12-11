-- Engine 07: orders now check Engine 06's permission tables (migration 0620) instead of the
-- immutable TradingPermission contract record: revocations live in the append-only
-- trading_permission_revocations table, so the contract record alone cannot show them.
--
-- * an order the engine originates (parent_order_id IS NULL) needs an APPROVED request whose
--   permission exists in trading_permissions for the order's mode and exact strategy version
--   and has no revocation row (no order without permission + risk approval);
-- * venue-created protective children (stop loss / take profit) inherit the parent's
--   authorisation and are always journaled, even after a revocation (they only reduce risk).
-- Expiry is checked in code and by the risk guard against the cycle's clock (historical replays
-- run on a simulated clock, so the database's wall clock cannot judge it).

CREATE OR REPLACE FUNCTION orders_require_permission_and_approval() RETURNS trigger AS $$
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
