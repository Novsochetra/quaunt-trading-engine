# Engine 06 - Validation & Risk: deterministic risk core (`quantlab.risk`)

Scope of this document: the **risk half** of Engine 06 (master plan §11 "Risk modules", consumed
by Engine 07's Pre-Trade Risk Guard, §12). The validation half (`quantlab.validation`: leakage,
OOS, walk-forward, approval manager) is built separately and will produce the `StrategyApproval`
and `TradingPermission` records this package checks.

## 1. Responsibility and boundaries

* Versioned, immutable **risk policies** (limits) created only by humans, audit-logged.
* A pure, deterministic **pre-trade guard** `evaluate(request, context, policy) -> RiskAssessment`.
* **Permission check** (exact strategy version, mode, instrument, policy, approval) incl. live gates.
* **Kill switch / emergency stop**: persistent (DB) + file override, works without the DB and
  without any AI component.
* **Drawdown / daily-loss monitors** and a **circuit breaker** that engages the kill switch.
* Persistence of every `RiskAssessment` (`risk_assessments` + `contract_records` + `audit_logs`).

Boundaries: `quantlab.risk` imports only `quantlab.common` and `quantlab.contracts`
(`tests/architecture/test_boundaries.py`, `tests/risk/test_isolation.py`). No AI, no network
clients, no randomness. It never places orders and never computes position sizes (Engine 07); it
only approves or rejects a fully specified `ExecutionRequest`.

## 2. Module design

| Module | Content |
|---|---|
| `policy.py` | `RiskLimits`, `InstrumentLimits`, `RiskPolicy` (frozen dataclasses, strict JSON parsing, content hash). |
| `context.py` | `RiskContext` (explicit evaluation snapshot), `MarketQuote`, JSON (de)serialisation for the CLI. |
| `guard.py` | `evaluate`, `check_permission`, `project_exposure`, `is_exposure_reducing`, `CHECK_NAMES`. Pure. |
| `monitors.py` | `EquityPoint`, `compute_state` (equity, peak, drawdown, day PnL, stage), `circuit_breaker`. Pure. |
| `killswitch.py` | `read_kill_switch`, `kill_switch_status`, `engage`, `disengage`, `engage_failsafe`, `engage_file`. |
| `store.py` | `create_policy`, `get_policy`, `policy_versions`, `record_assessment`, `get_assessment`, `assess_and_record`, `run_circuit_breaker`. |
| `cli.py` | `quantlab risk ...` commands. |

### Units and numeric rules

All money/quantity math uses `Decimal` (never float). `*_quote` = policy quote asset (e.g. USDT):
notional, equity, PnL. Quantities are base units (BTC), prices quote per base unit, `*_fraction`
dimensionless (0.10 = 10 %), `*_seconds` wall-clock seconds, leverage = gross exposure / equity.
Policy decimals must be JSON **strings** (or integers); floats are rejected. Check
`limit`/`observed` values in `RiskAssessment.checks` are exact decimal strings where they are money
or quantities.

**Limit semantics (uniform):** a `max_*` limit or drawdown threshold is respected when
`observed <= limit`; equality passes, anything above is a breach.

### Policy limits (`RiskLimits`, all keys required, unknown keys rejected)

| Key | Meaning |
|---|---|
| `quote_asset` | quote asset of all notionals; request instrument must be quoted in it |
| `allowed_modes` | subset of `paper`, `live` |
| `instruments` | `venue:market_type:symbol` -> `{tick_size, lot_size, min_qty, max_qty}`; also the instrument allow-list |
| `max_position_notional_quote` | worst-case \|position\| x mark per instrument after the order (also capped by the permission's `max_position_notional_quote`) |
| `max_portfolio_exposure_quote` | gross worst-case exposure across instruments after the order |
| `max_leverage` | gross exposure / equity (also capped by the permission's `max_leverage`) |
| `max_daily_loss_quote` | realized + unrealized loss since 00:00 UTC |
| `drawdown_reduce_only_fraction` / `drawdown_halt_fraction` | staged drawdown response (`reduce_only <= halt < 1`) |
| `max_open_positions` | instruments with a position or a working order after the order |
| `max_order_notional_quote` | qty x (limit price, or mark for market orders) |
| `max_price_deviation_fraction` | limit orders: \|limit - mark\| / mark |
| `require_stop_loss` | exposure-increasing orders need a protective stop on the correct side of entry |
| `max_data_age_seconds` | max age of mark prices and position snapshots |
| `duplicate_window_seconds` | idempotency keys seen within this window are duplicates |

## 3. Pre-trade guard (data flow)

```text
Engine 07 builds ExecutionRequest + RiskContext (positions, open orders, marks, equity, day PnL,
peak equity, recent client order ids, connection status, permission, approval, stop price)
        |
assess_and_record(conn, request, context, policy, data_dir)
   |- read_kill_switch(conn, data_dir)       file OR DB, any failure => engaged
   |- evaluate(request, context', policy)    pure; settings.live_trading_enabled
   '- record_assessment(...)                 risk_assessments + contract_records + audit_logs
        |
decision == "approve"  -> Engine 07 may submit (with assessment_id on the request)
decision == "reject"   -> must not submit
```

`evaluate` always runs **every** check and records it (`check`, `passed`, `limit`, `observed`,
`message`), in the fixed order `CHECK_NAMES`. The decision is `approve` only if all passed. Any
missing (`None`), stale, inconsistent or unparsable input fails the checks needing it; an
exception inside a check fails that check; an exception outside the checks yields a single
failed `evaluation_error` check. `evaluate` never reads the clock (uses `context.now`), the DB or
the network; identical inputs give an identical assessment (deterministic id from request,
policy hash, time and check results).

Checks: `mode_allowed`, `instrument_allowed`, `permission_present`, `permission_id_match`,
`permission_strategy_match`, `permission_mode_match`, `permission_instrument_match`,
`permission_not_revoked`, `permission_validity_window` (`granted_at <= now < expires_at`),
`permission_policy_match`, `strategy_approval_valid`, `live_requires_human_approval`,
`live_trading_enabled`, `kill_switch`, `exchange_connection`, `market_data_freshness`,
`position_data_freshness` (also requires `reconciled` snapshots of the request's mode),
`duplicate_order` (recent keys within window, or a working order with the same client order id),
`order_quantity_positive`, `order_quantity_bounds`, `order_lot_size`, `order_price_fields`,
`order_tick_size`, `price_band`, `reduce_only_consistency`, `max_order_notional`,
`max_position_notional`, `max_portfolio_exposure`, `max_leverage`, `max_open_positions`,
`max_daily_loss`, `drawdown_reduce_only`, `drawdown_halt`, `stop_loss`.

**Worst-case exposure.** Per instrument with net position `q`, working buys `B`, working sells
`S` (remaining quantities): exposure `max(|q+B|, |q-S|)`; the new order is added to `B` or `S`.
Valued at the context mark price (`market[instrument].mark_price`), which must exist and be fresh
for every instrument with exposure.

**Exposure-reducing orders.** An order is exposure-reducing iff `reduce_only` is set, the
instrument has a non-zero position of the opposite sign, and `qty + remaining working orders on
the same side <= |q|` (cannot flip). Design choice: such orders stay **allowed** while the kill
switch is engaged, the daily loss is breached or either drawdown threshold is exceeded, and they
pass position/exposure/leverage/open-position limits (they can only lower them) and the stop-loss
requirement - so positions can always be closed in an emergency. They are still subject to
permission, live, connectivity, freshness, duplicate, order-validity and order-notional checks.
A `reduce_only` order that would not reduce exposure fails `reduce_only_consistency`.

**Permission rules.** Exact `strategy_id` + `strategy_version`, permission id, mode, full
`InstrumentRef`, not revoked, validity window, `risk_policy_id/version` equal to the evaluated
policy, and a matching `StrategyApproval` (`approval_id`, same strategy version, `approved`,
decided not in the future). Paper: approver human or system, stage `paper_trading`,
`human_approval` or `controlled_live_eligible`. **Live:** approver must be **human**, stage
`controlled_live_eligible`, AND the global setting `live_trading_enabled`
(`QUANTLAB_LIVE_TRADING_ENABLED=true`, default false) - read from `Settings`, never from the
context. Live is therefore rejected by default even with a valid human live permission.

## 4. Kill switch

* State = file `<data_dir>/KILL_SWITCH` present **OR** latest `risk_kill_switch` row engaged
  **OR** DB unknown (no connection, connect error, query error) => engaged. Reads use a savepoint
  so a failing read cannot poison the caller's transaction.
* `engage`: any actor (human, system, AI) with a reason - it only makes the system safer.
  `engage_failsafe` commits in its own short-timeout connection and falls back to creating the
  file if the DB is unavailable.
* `disengage`: human actor + non-empty reason only (code + DB `CHECK (engaged OR
  actor_type='human')`). It never deletes the file: an operator removes the file by hand.
* All DB transitions are audit-logged (`kill_switch.engage` / `kill_switch.disengage`).
* Circuit breaker (`run_circuit_breaker`): from the equity series, engages the kill switch
  (actor `system:engine06.risk.circuit_breaker`) when drawdown > `drawdown_halt_fraction`, equity
  <= 0, or day loss > `max_daily_loss_quote`. Does not add duplicate transitions while engaged.
  `reduce_only` drawdown is a transient guard stage (recovers with equity); `halt` and daily loss
  are persistent until a human disengages.

## 5. Monitors

`compute_state(points, now, limits)`: uses only points `ts <= now`; equity = last point, peak =
running max, drawdown = `(peak - equity) / peak`, day PnL = equity - last equity at or before
00:00 UTC of `now` (unknown if none -> guard fails closed). Equity is assumed flow-adjusted
(deposits/withdrawals not handled).

## 6. Contracts in / out

* In: `ExecutionRequest` (Engine 07), `TradingPermission`, `StrategyApproval` (Engine 06
  validation), `PositionSnapshot`, `OrderRecord` (Engine 07) - all schema-validated when parsed.
* Out: `RiskAssessment` (`subject_type='execution_request'`, `evaluator='deterministic'`).
* No contract schema was changed.

## 7. Database (`db/migrations/0600_risk_core.sql`)

| Table | Notes |
|---|---|
| `risk_policies` | PK `(policy_id, version)`, `limits` JSONB, `limits_hash`, `created_by_type CHECK = 'human'`, append-only trigger. |
| `risk_kill_switch` | append-only transitions `(engaged, reason, actor_type, actor_id, changed_at)`; latest row = state; `CHECK (engaged OR actor_type = 'human')`. |
| `risk_assessments` | PK `assessment_id`, decision, `failed_checks[]`, payload + hash, FK to `risk_policies`, `CHECK (approve <=> no failed checks)`, append-only. |

## 8. Failure and recovery

* Missing/stale/unknown inputs: reject (see §3). DB unavailable: kill switch reads as engaged;
  `assess_and_record` raises if it cannot persist, so no approval is ever returned without a
  stored record. Engaging with the DB down writes the file. Recovery from an engaged switch
  always requires a human (`disengage` and/or removing the file).
* Policies are immutable; a mistake is fixed by creating a new version and pointing new
  permissions at it. Corrupted rows are detected by hash on read.

## 9. Security and observability

* No AI can create policies (`ActorNotAllowedError`; DB CHECK), disengage the kill switch
  (`KillSwitchError`; DB CHECK) or influence a decision (AI is not imported; `RiskAssessment`
  evaluator is the constant `deterministic`; AI-approved strategy approvals are invalid by schema
  and re-checked by the guard).
* Audit: policy versions, kill switch transitions and every assessment are in `audit_logs`.
  `assess_and_record` and the circuit breaker emit structured JSON log events.
* The CLI cannot authenticate its user; the declared `--actor` is recorded.

## 10. Usage (CLI)

```bash
# policy file: {"policy_id": "core", "limits": {...see §2...}}
quantlab risk policy-create --file policy.json --actor human:alice
quantlab risk policy-show --policy-id core [--version 2]
quantlab risk kill-switch engage --reason "exchange incident" --actor human:alice
quantlab risk kill-switch status
quantlab risk kill-switch disengage --reason "incident resolved" --actor human:alice
touch "$QUANTLAB_DATA_DIR/KILL_SWITCH"   # emergency stop without DB or Python
# offline evaluation (context JSON = RiskContext.to_json(); policy from file or from DB by the
# permission's risk_policy_id/version); exit 0 approve, 1 reject, 2 invalid input
quantlab risk evaluate --request-file req.json --context-file ctx.json [--policy-file p.json] [--record]
```

Until `quantlab.risk.cli` is listed in `quantlab/cli.py:COMMAND_MODULES`, use
`python -m quantlab.risk.cli risk ...` (same arguments).

Python (Engine 07):

```python
from quantlab.risk import RiskContext, MarketQuote, assess_and_record, get_policy
policy = get_policy(conn, permission.risk_policy_id, permission.risk_policy_version)
assessment = assess_and_record(conn, request, context, policy, data_dir=settings.data_dir)
if assessment.decision != "approve":
    ...  # do not submit; failed checks are in assessment.checks
```

## 11. Test plan / evidence

`python/tests/risk/` (SYNTHETIC inputs from `factories.py`; DB tests use the temp DB fixture):
`test_guard_checks.py` (every check: pass, fail, boundary equality, missing input),
`test_permission.py` (permission + live gates), `test_policy.py`, `test_monitors.py`,
`test_properties.py` (hypothesis), `test_killswitch.py`, `test_store.py`, `test_cli.py`,
`test_isolation.py`.

## 12. Known limitations

* `ExecutionRequest` has no stop-loss field; the protective stop is passed as
  `RiskContext.stop_loss_price`. Recommended: Engine 07 adds `stop_loss_price` to the contract.
* Single quote asset per policy/account; positions in other quote assets are not converted.
* No check on the age of the request/signal itself (`created_at`); Engine 07 should drop stale
  signals. Market orders are valued at mark (no slippage buffer).
* Daily PnL / drawdown are computed from a caller-supplied equity series without cash-flow
  adjustment.
* CLI actor identity is declared, not authenticated.

## 13. Acceptance checklist

- [x] **Risk checks are deterministic** - `test_evaluation_is_deterministic`,
  `test_properties.py::test_deterministic`, `test_isolation.py::test_no_ai_or_network_imports`
  (no clock/network/random), pure `evaluate` with explicit `context.now`.
- [x] **Limits configurable** - `RiskLimits` (15 keys) per versioned policy; `test_policy.py`.
- [x] **Limits tested** - one test group per check incl. boundary equality and missing input in
  `test_guard_checks.py` (e.g. `test_leverage_boundary`, `test_daily_loss_boundary`,
  `test_drawdown_halt_boundary`, `test_price_band_boundary`, `test_any_missing_input_rejects`);
  `test_properties.py::test_approved_never_exceeds_position_exposure_or_leverage`.
- [x] **Limits audited / immutable** - `test_store.py::test_policy_versions_are_immutable`,
  `test_policy_changes_are_audited`, `test_record_assessment_idempotent_and_published`.
- [x] **No AI can bypass a failed gate** - decision = all checks passed (fail closed,
  `test_unexpected_exception_rejects`); AI cannot create policies
  (`test_only_humans_create_policies`, `test_db_rejects_non_human_policy_rows`), cannot disengage
  the kill switch (`test_ai_may_engage_but_never_disengage`,
  `test_db_constraint_blocks_non_human_disengage`), cannot approve strategies
  (`test_ai_cannot_produce_an_approving_strategy_approval`, `test_live_requires_human_approver`);
  persisted kill switch overrides the caller's context
  (`test_assess_and_record_uses_persisted_kill_switch`).
- [x] **Emergency shutdown works independently of AI** - file override and DB-failure fail-closed:
  `test_file_overrides_db`, `test_no_connection_means_engaged`,
  `test_unreachable_database_means_engaged`, `test_db_error_means_engaged_and_does_not_poison_transaction`,
  `test_engage_failsafe_falls_back_to_file`, `test_circuit_breaker_engages_kill_switch`,
  `test_circuit_breaker_db_down_uses_file`, `test_kill_switch_engaged_only_exposure_reducing_approved`,
  `test_assess_and_record_db_failure_never_approves`.
- [x] **Live disabled by default** - `test_live_rejected_by_default_even_with_human_live_permission`,
  `test_settings_default_reads_environment`, `test_live_always_rejected_when_flag_off`.
- [x] **Approval tied to a specific strategy version** - `test_exact_strategy_version_required`,
  `test_invalid_approval`.
- [x] **Duplicate order prevention** - `test_duplicate_within_window`,
  `test_duplicate_window_boundary`, `test_duplicate_of_working_order`,
  `test_duplicates_always_rejected`.

## Addendum (integration) - wind-down after revocation or expiry

`check_permission(..., exposure_reducing=...)`: a permission that was granted for the exact
strategy version/mode/instrument but is now **revoked or expired** still lets
**exposure-reducing** orders pass `permission_not_revoked` / `permission_validity_window`, so a
paused/retired strategy can always close its positions. All other permission checks (exact
version, mode, instrument, policy, approval, live flag) still apply; new exposure and position
flips are rejected. Tests: `test_permission.py::test_revoked_or_expired_permission_allows_exposure_reducing_wind_down`,
`test_wind_down_still_requires_matching_version_and_mode`, `test_revoked_permission_does_not_allow_flip`.
