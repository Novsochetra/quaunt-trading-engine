"""Data Leakage Checker (master plan §11, §5.3).

Every check returns a :class:`~quantlab.validation.policy.GateResult` (``kind='integrity'``)
that goes into ``ValidationReport.leakage_checks``. ``blocking=False`` marks a warning that is
reported but not counted in ``leakage.blocking_findings``.

Dynamic check
    :func:`future_perturbation_check` - for several cut points ``c`` inside the window, all data
    available after ``c`` is perturbed (:func:`~quantlab.validation.dataops.perturb_future`) and
    the strategy re-run. Every feature value and every decision at a bar closing at or before
    ``c`` must be bit-identical (relative tolerance 1e-9 for floats). A strategy that reads the
    next bar's close is caught at the bar just before the cut.

Static checks
    :func:`warmup_check` (all signal features available before the window starts, i.e. the
    lookbacks are covered by history), :func:`execution_timing_check` (no fill before the close
    of its signal bar: next-bar execution), :func:`split_checks` (IS/OOS ordered and disjoint,
    split identical to the pre-declared one, OOS disjoint from every parameter-selection window
    and not already used by another version), :func:`dataset_check` (dataset hashes),
    :func:`code_commit_check` (warning only).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import numpy as np
import polars as pl

from quantlab.common.timeutils import ensure_utc, interval_delta, to_iso_z
from quantlab.contracts.generated.strategy_specification_schema import StrategySpecification
from quantlab.strategy.backtest import BacktestResult, Engine, prepare_frame, run_backtest
from quantlab.strategy.base import ParamValue
from quantlab.strategy.data import StrategyData
from quantlab.strategy.spec import effective_params, load_impl
from quantlab.validation.dataops import perturb_future, recompute_regime
from quantlab.validation.policy import GateResult

Window = tuple[datetime, datetime]


def _finding(  # noqa: PLR0917
    gate: str,
    passed: bool,
    metric: str | None,
    value: float | None,
    threshold: float | None,
    comparator: Any,
    details: str,
    blocking: bool = True,
) -> GateResult:
    tag = "blocking" if blocking else "warning"
    return GateResult(
        gate,
        passed,
        metric,
        value,
        threshold,
        comparator,
        f"[{tag}] {details}",
        "integrity",
        blocking,
    )


def overlaps(a: Window, b: Window) -> bool:
    return ensure_utc(a[0]) < ensure_utc(b[1]) and ensure_utc(b[0]) < ensure_utc(a[1])


# --------------------------------------------------------------------------- dynamic
def _frame_mismatches(f0: pl.DataFrame, f1: pl.DataFrame, cut: datetime) -> tuple[int, list[str]]:
    a = f0.filter(pl.col("close_time") <= cut)
    b = f1.filter(pl.col("close_time") <= cut)
    if a.height != b.height:
        return abs(a.height - b.height) + 1, ["row count differs"]
    bad = 0
    cols: list[str] = []
    for name in a.columns:
        if name not in b.columns:
            bad += a.height
            cols.append(name)
            continue
        sa, sb = a[name], b[name]
        if sa.dtype.is_numeric():
            x = sa.cast(pl.Float64).fill_null(np.nan).to_numpy()
            y = sb.cast(pl.Float64).fill_null(np.nan).to_numpy()
            both_nan = np.isnan(x) & np.isnan(y)
            close = np.isclose(x, y, rtol=1e-9, atol=1e-12) | both_nan
            n = int((~close).sum())
        else:
            n = int(sum(u != v for u, v in zip(sa.to_list(), sb.to_list(), strict=True)))
        if n:
            bad += n
            cols.append(name)
    return bad, cols


def _decision_keys(res: BacktestResult, cut: datetime) -> list[tuple[str, str, float]]:
    return [
        (to_iso_z(d.bar_close_time), d.decision.action, round(d.decision.target_exposure, 9))
        for d in res.decisions
        if d.bar_close_time <= cut
    ]


def cut_points(frame: pl.DataFrame, start: datetime, end: datetime, n: int) -> list[datetime]:
    w = frame.filter((pl.col("open_time") >= start) & (pl.col("close_time") <= end))
    if w.height < 4 or n < 1:
        return []
    pos = sorted({int(w.height * k / (n + 1)) for k in range(1, n + 1)})
    return [w["close_time"][p] for p in pos if 0 < p < w.height - 1]


def future_perturbation_check(
    spec: StrategySpecification,
    data: StrategyData,
    start: datetime,
    end: datetime,
    *,
    seed: int,
    n_cuts: int = 3,
    engine: Engine = "event_driven",
    overrides: Sequence[Mapping[str, Any]] = (),
    regime_from_engine04: bool = False,
) -> list[GateResult]:
    start, end = ensure_utc(start), ensure_utc(end)
    params: dict[str, ParamValue] = effective_params(spec, overrides)
    impl = load_impl(spec)
    base_data = recompute_regime(data) if regime_from_engine04 else data
    f0 = prepare_frame(spec, base_data, params, impl)
    r0 = run_backtest(spec, base_data, start, end, engine=engine, overrides=overrides)
    cuts = cut_points(f0, start, end, n_cuts)
    feat_bad = dec_bad = 0
    notes: list[str] = []
    for k, cut in enumerate(cuts):
        pert = perturb_future(base_data, cut, seed + k, regime_from_engine04=regime_from_engine04)
        f1 = prepare_frame(spec, pert, params, impl)
        n, cols = _frame_mismatches(f0, f1, cut)
        feat_bad += n
        if n:
            notes.append(f"cut {to_iso_z(cut)}: {n} feature values changed in {sorted(cols)[:8]}")
        r1 = run_backtest(spec, pert, start, end, engine=engine, overrides=overrides)
        d0, d1 = _decision_keys(r0, cut), _decision_keys(r1, cut)
        m = sum(a != b for a, b in zip(d0, d1, strict=False)) + abs(len(d0) - len(d1))
        dec_bad += m
        if m:
            notes.append(f"cut {to_iso_z(cut)}: {m} decisions at/before the cut changed")
    tested = f"{len(cuts)} cut points, seed {seed}" + (
        ", regime labels recomputed by Engine 04" if regime_from_engine04 else ""
    )
    if not cuts:
        return [
            _finding(
                "future_perturbation",
                False,
                "leakage.perturbation_cuts",
                0.0,
                1.0,
                ">=",
                "window too short for the perturbation test",
            )
        ]
    return [
        _finding(
            "future_perturbation_features",
            feat_bad == 0,
            "leakage.perturbed_feature_mismatches",
            float(feat_bad),
            0.0,
            "==",
            f"features at bars <= cut unchanged when later data is perturbed ({tested}); "
            + ("; ".join(notes) if notes else "no change"),
        ),
        _finding(
            "future_perturbation_decisions",
            dec_bad == 0,
            "leakage.perturbed_decision_mismatches",
            float(dec_bad),
            0.0,
            "==",
            f"decisions at bars <= cut unchanged when later data is perturbed ({tested})",
        ),
    ]


# --------------------------------------------------------------------------- static
def warmup_check(
    spec: StrategySpecification,
    data: StrategyData,
    start: datetime,
    overrides: Sequence[Mapping[str, Any]] = (),
) -> GateResult:
    """All signal features must be available (lookbacks satisfied) before the window starts."""
    impl = load_impl(spec)
    params = effective_params(spec, overrides)
    frame = prepare_frame(spec, data, params, impl)
    start = ensure_utc(start)
    cols = [sf.column for sf in impl.signal_features if sf.column in frame.columns]
    ready_times: list[datetime] = []
    never: list[str] = []
    for c in cols:
        s = frame[c].cast(pl.Float64, strict=False)
        ok = (s.is_not_null() & s.is_finite()).to_numpy()
        idx = np.flatnonzero(ok)
        if idx.size == 0:
            never.append(c)
        else:
            ready_times.append(frame["close_time"][int(idx[0])])
    if never:
        return _finding(
            "feature_warmup",
            False,
            "leakage.warmup_margin_bars",
            None,
            0.0,
            ">=",
            f"signal features never available: {never}",
        )
    ready = max(ready_times) if ready_times else frame["close_time"][0]
    bar = interval_delta(spec.timeframe)
    margin = (start - ready) / bar
    return _finding(
        "feature_warmup",
        margin >= 0,
        "leakage.warmup_margin_bars",
        float(margin),
        0.0,
        ">=",
        f"all signal features {cols} available from {to_iso_z(ready)}; window starts "
        f"{to_iso_z(start)} (history covers the lookbacks: margin {margin:.0f} bars)",
    )


def execution_timing_check(result: BacktestResult, label: str = "is") -> GateResult:
    """Every fill happens at or after the close of the bar whose signal triggered it."""
    by_signal = {d.signal_id: d for d in result.decisions}
    violations = 0
    checked = 0
    for t in result.trades:
        sbc = t.meta.get("signal_bar_close")
        if sbc:
            checked += 1
            if ensure_utc(t.entry_time) < ensure_utc(datetime.fromisoformat(str(sbc))):
                violations += 1
        for sid in t.signal_ids:
            d = by_signal.get(sid)
            if d is None:
                continue
            checked += 1
            fill_time = t.entry_time if d.decision.is_entry else t.exit_time
            if ensure_utc(fill_time) < ensure_utc(d.bar_close_time):
                violations += 1
    return _finding(
        f"next_bar_execution_{label}",
        violations == 0,
        "leakage.same_bar_executions",
        float(violations),
        0.0,
        "==",
        f"{checked} signal->fill pairs checked: fills must not precede the signal bar close",
    )


@dataclass(frozen=True)
class SplitContext:
    """What the split checks need to know about prior use of the data (from the DB)."""

    declared: Window | None = None  # pre-declared OOS for this exact version (None = first)
    declared_in_sample: Window | None = None
    selection_windows: tuple[tuple[str, Window], ...] = ()  # (label, window) param selection
    exploration_windows: tuple[tuple[str, Window], ...] = ()  # (label, window) other runs
    prior_oos_windows: tuple[tuple[str, Window], ...] = ()  # (label, window) other versions


def split_checks(in_sample: Window, oos: Window, ctx: SplitContext) -> list[GateResult]:
    is_s, is_e = ensure_utc(in_sample[0]), ensure_utc(in_sample[1])
    oo_s, oo_e = ensure_utc(oos[0]), ensure_utc(oos[1])
    out = [
        _finding(
            "is_oos_disjoint",
            is_s < is_e <= oo_s < oo_e,
            "leakage.is_oos_overlap",
            0.0 if is_e <= oo_s else 1.0,
            0.0,
            "==",
            f"IS [{to_iso_z(is_s)}, {to_iso_z(is_e)}) must end before OOS "
            f"[{to_iso_z(oo_s)}, {to_iso_z(oo_e)})",
        )
    ]
    same = ctx.declared is None or (
        ctx.declared == (oo_s, oo_e)
        and (ctx.declared_in_sample is None or ctx.declared_in_sample == (is_s, is_e))
    )
    out.append(
        _finding(
            "split_predeclared",
            same,
            "leakage.split_changed",
            0.0 if same else 1.0,
            0.0,
            "==",
            "IS/OOS split equals the split declared at the first validation request of this version"
            if ctx.declared is not None
            else "split declared now (first request)",
        )
    )
    sel = [lab for lab, w in ctx.selection_windows if overlaps(w, (oo_s, oo_e))]
    out.append(
        _finding(
            "oos_disjoint_from_parameter_selection",
            not sel,
            "leakage.oos_selection_overlaps",
            float(len(sel)),
            0.0,
            "==",
            "OOS overlaps parameter-selection data: " + ", ".join(sel[:5])
            if sel
            else f"{len(ctx.selection_windows)} parameter-selection windows, none touch the OOS",
        )
    )
    prior = [lab for lab, w in ctx.prior_oos_windows if overlaps(w, (oo_s, oo_e))]
    out.append(
        _finding(
            "oos_not_reused_by_other_version",
            not prior,
            "leakage.oos_reused",
            float(len(prior)),
            0.0,
            "==",
            "OOS already evaluated for: " + ", ".join(prior[:5])
            if prior
            else "OOS not previously evaluated for another version of this strategy",
        )
    )
    seen = [lab for lab, w in ctx.exploration_windows if overlaps(w, (oo_s, oo_e))]
    out.append(
        _finding(
            "oos_not_viewed_in_exploration",
            not seen,
            "leakage.oos_exploration_overlaps",
            float(len(seen)),
            0.0,
            "==",
            (
                f"{len(seen)} exploratory backtests already covered the OOS window (no parameters "
                "were selected on them, but the researcher has seen that period)"
            )
            if seen
            else "no exploratory backtest covered the OOS window",
            blocking=False,
        )
    )
    return out


def dataset_check(
    requested: Sequence[Mapping[str, Any]],
    loaded: Sequence[Mapping[str, Any]],
    verify_file: Callable[[Mapping[str, Any]], bool] | None,
) -> GateResult:
    """Requested refs must verify (SHA-256 of the stored file) and be exactly what was read."""
    req = {(r["dataset_id"], int(r["dataset_version"]), r["content_hash"]) for r in requested}
    problems: list[str] = []
    for r in requested:
        if verify_file is not None and not verify_file(r):
            problems.append(f"{r['dataset_id']}@v{r['dataset_version']}: hash mismatch / missing")
    for r in loaded:
        key = (r["dataset_id"], int(r["dataset_version"]), r["content_hash"])
        if key not in req:
            problems.append(f"{r['dataset_id']}@v{r['dataset_version']} read but not pinned")
    return _finding(
        "dataset_hashes_verified",
        not problems,
        "integrity.dataset_mismatches",
        float(len(problems)),
        0.0,
        "==",
        "; ".join(problems)
        if problems
        else f"{len(requested)} dataset refs verified by SHA-256 and pinned",
    )


def code_commit_check(spec_commit: str | None, current_commit: str | None) -> GateResult:
    same = spec_commit is not None and spec_commit == current_commit
    return _finding(
        "strategy_code_commit",
        same,
        None,
        None,
        None,
        None,
        f"spec registered at code commit {spec_commit}; validator runs {current_commit}"
        + ("" if same else " - results reflect the current implementation code"),
        blocking=False,
    )


def blocking_count(checks: Sequence[GateResult]) -> int:
    return sum(1 for c in checks if c.blocking and not c.passed)
