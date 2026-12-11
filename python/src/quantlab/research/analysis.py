"""Conditional forward-return / regression / correlation analysis on an analysis frame.

Produces contract-ready test records (one *primary* test per horizon or per regressor and
horizon, multiple-testing corrected across the experiment) plus descriptive and robustness
metrics (``MetricRow``): medians and median-difference CIs, secondary tests on
non-overlapping subsamples, sample-size/power warnings, and period/regime split stability
(per-group tests, sign consistency, leave-one-group-out).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

import numpy as np
import numpy.typing as npt
import polars as pl
from scipy.stats import norm

from quantlab.research import stats
from quantlab.research.conditions import condition_valid, identifiers, to_expr
from quantlab.research.frames import AnalysisFrame
from quantlab.research.stats import Alternative, Correction, FloatArray, TestResult

PRIMARY_TESTS = ("welch_t", "mann_whitney", "bootstrap", "hac_t", "block_bootstrap")
OVERLAP_MODES = ("non_overlapping", "newey_west", "block_bootstrap", "none")
MIN_GROUP_N = 10
DEFAULT_SPLITS = ("year",)


class AnalysisConfigError(ValueError):
    """Experiment definition is not analysable as specified (run is recorded as failed)."""


@dataclass(frozen=True)
class MetricRow:
    metric: str
    horizon_bars: int  # 0 = not horizon specific
    group: str  # '' = overall, else e.g. 'year=2024'
    value: float | None


@dataclass(frozen=True)
class AnalysisConfig:
    method: str
    test_name: str
    alpha: float
    alternative: Alternative
    correction: Correction
    overlap: str
    seed: int | None
    n_boot: int = 2000
    ci_level: float = 0.95
    split_by: tuple[str, ...] = DEFAULT_SPLITS
    min_sample_size: int = stats.MIN_SAMPLE_WARN


@dataclass
class AnalysisOutput:
    tests: list[dict[str, Any]] = field(default_factory=list)
    metrics: list[MetricRow] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    sample_size: int = 0


def validate_config(cfg: AnalysisConfig) -> None:
    if cfg.overlap not in OVERLAP_MODES:
        raise AnalysisConfigError(f"unknown overlap_handling {cfg.overlap!r}")
    if cfg.method in ("conditional_forward_returns", "regime_conditional"):
        if cfg.test_name not in PRIMARY_TESTS:
            raise AnalysisConfigError(
                f"unknown statistical_test.name {cfg.test_name!r}; expected {PRIMARY_TESTS}"
            )
        if cfg.overlap == "newey_west" and cfg.test_name != "hac_t":
            raise AnalysisConfigError("overlap_handling 'newey_west' requires test 'hac_t'")
        if cfg.overlap == "block_bootstrap" and cfg.test_name != "block_bootstrap":
            raise AnalysisConfigError(
                "overlap_handling 'block_bootstrap' requires test 'block_bootstrap'"
            )
    if cfg.test_name in ("bootstrap", "block_bootstrap") and cfg.seed is None:
        raise AnalysisConfigError("bootstrap tests require random_seed")
    if cfg.method == "regime_conditional" and not [s for s in cfg.split_by if s != "year"]:
        raise AnalysisConfigError("regime_conditional requires a regime split column")


# ------------------------------------------------------------------------------ helpers
def test_record(
    name: str,
    horizon: int,
    res: TestResult,
    effect: float | None,
    effect_name: str,
) -> dict[str, Any]:
    """``ExperimentResult.tests`` item (p_value_adjusted/significance filled later)."""
    return {
        "name": name,
        "horizon_bars": horizon,
        "statistic": _clean(res.statistic),
        "p_value": _clean(res.p_value),
        "p_value_adjusted": None,
        "effect_size": _clean(effect),
        "effect_size_name": effect_name,
        "ci_low": _clean(res.ci_low),
        "ci_high": _clean(res.ci_high),
        "ci_level": res.ci_level,
        "n_treatment": res.n_treatment,
        "n_baseline": res.n_baseline,
        "treatment_mean": _clean(res.treatment_mean),
        "baseline_mean": _clean(res.baseline_mean),
        "significant_after_correction": None,
    }


def apply_correction(tests: list[dict[str, Any]], correction: Correction, alpha: float) -> None:
    adj = stats.adjust_pvalues([t["p_value"] for t in tests], correction)
    for t, a in zip(tests, adj, strict=True):
        t["p_value_adjusted"] = a
        t["significant_after_correction"] = None if a is None else bool(a <= alpha)


def _clean(x: float | None) -> float | None:
    return x if x is not None and math.isfinite(x) else None


def split_key(frame: pl.DataFrame, split: str) -> pl.Series:
    """Group labels for a split: ``year``/``quarter``/``month`` from ``open_time`` or any
    categorical column present in the frame (e.g. regime labels supplied by Engine 04)."""
    if split == "year":
        return frame["open_time"].dt.year().cast(pl.String)
    if split == "quarter":
        return (
            frame["open_time"].dt.year().cast(pl.String)
            + "Q"
            + frame["open_time"].dt.quarter().cast(pl.String)
        )
    if split == "month":
        return frame["open_time"].dt.strftime("%Y-%m")
    if split not in frame.columns:
        raise AnalysisConfigError(f"split column {split!r} not in analysis frame")
    return frame[split].cast(pl.String).fill_null("null")


@dataclass(frozen=True)
class _Sample:
    values: FloatArray  # time-ordered union
    treat: npt.NDArray[np.bool_]
    positions: npt.NDArray[np.int64]
    groups: dict[str, npt.NDArray[np.str_]]
    one_sample: bool


def _primary(s: _Sample, cfg: AnalysisConfig, horizon: int, seed_offset: int = 0) -> TestResult:
    vals, treat = s.values, s.treat
    x = vals[treat]
    y = vals[~treat]
    seed = (cfg.seed or 0) + seed_offset
    if s.one_sample:
        if cfg.test_name == "hac_t":
            lags = horizon - 1 if cfg.overlap == "newey_west" else 0
            return stats.hac_mean(x, lags, cfg.alternative, cfg.ci_level)
        if cfg.test_name == "block_bootstrap":
            raise AnalysisConfigError("block_bootstrap with baseline 'zero' is not supported")
        return stats.one_sample_t_test(x, cfg.alternative, cfg.ci_level)
    if cfg.test_name == "welch_t":
        return stats.welch_t_test(x, y, cfg.alternative, cfg.ci_level)
    if cfg.test_name == "mann_whitney":
        return stats.mann_whitney(x, y, cfg.alternative, cfg.ci_level)
    if cfg.test_name == "bootstrap":
        return stats.bootstrap_mean_diff(
            x, y, seed=seed, n_boot=cfg.n_boot, alternative=cfg.alternative, ci_level=cfg.ci_level
        )
    if cfg.test_name == "hac_t":
        lags = horizon - 1 if cfg.overlap == "newey_west" else 0
        return stats.hac_mean_diff(vals, treat, lags, cfg.alternative, cfg.ci_level)
    return stats.block_bootstrap_mean_diff(
        vals,
        treat,
        block_length=stats.default_block_length(vals.size, horizon),
        seed=seed,
        n_boot=cfg.n_boot,
        alternative=cfg.alternative,
        ci_level=cfg.ci_level,
    )


def _effect(s: _Sample) -> float | None:
    x = s.values[s.treat]
    if s.one_sample:
        return stats.one_sample_d(x)
    return stats.hedges_g(x, s.values[~s.treat])


def _subset(s: _Sample, mask: npt.NDArray[np.bool_]) -> _Sample:
    return _Sample(
        s.values[mask],
        s.treat[mask],
        s.positions[mask],
        {k: v[mask] for k, v in s.groups.items()},
        s.one_sample,
    )


# --------------------------------------------------------------------- conditional analysis
def _baseline_mask(frame: pl.DataFrame, baseline: str) -> tuple[pl.Expr | None, list[str]]:
    b = baseline.strip()
    if b == "complement":
        return pl.lit(True), []
    if b == "zero":
        return None, []
    if b.startswith("where:"):
        expr_text = b[len("where:") :]
        return to_expr(expr_text), identifiers(expr_text)
    raise AnalysisConfigError(
        f"unknown baseline {baseline!r}; expected 'complement', 'zero' or 'where: <expr>'"
    )


def analyze_conditional(
    af: AnalysisFrame, condition: str, baseline: str, cfg: AnalysisConfig
) -> AnalysisOutput:
    """Treatment (``condition``) vs baseline forward-label comparison for every horizon."""
    validate_config(cfg)
    frame = af.frame
    cond_ids = identifiers(condition)
    unknown = [i for i in cond_ids if i not in frame.columns]
    if unknown:
        raise AnalysisConfigError(f"condition references unknown columns {unknown}")
    base_expr, base_ids = _baseline_mask(frame, baseline)
    unknown = [i for i in base_ids if i not in frame.columns]
    if unknown:
        raise AnalysisConfigError(f"baseline references unknown columns {unknown}")
    valid = condition_valid(condition)
    for i in base_ids:
        valid = valid & pl.col(i).is_not_null()
    treat_expr = to_expr(condition).fill_null(False)
    one_sample = base_expr is None
    member = treat_expr if one_sample else treat_expr | base_expr.fill_null(False)  # type: ignore[union-attr]
    out = AnalysisOutput()
    used_rows: set[int] = set()
    splits = list(dict.fromkeys(cfg.split_by))
    for h, col in sorted(af.label_columns.items()):
        sub = frame.filter(valid & pl.col(col).is_not_null() & member).sort("open_time")
        if cfg.overlap == "non_overlapping":
            sub = sub.filter(pl.col("bar_number") % h == 0)
        treat = sub.select(treat_expr.alias("_t"))["_t"].to_numpy().astype(bool)
        s = _Sample(
            sub[col].cast(pl.Float64).to_numpy(),
            treat,
            sub["bar_number"].to_numpy().astype(np.int64),
            {sp: split_key(sub, sp).to_numpy().astype(str) for sp in splits},
            one_sample,
        )
        used_rows.update(sub["bar_number"].to_list())
        res = _primary(s, cfg, h)
        eff = _effect(s)
        out.tests.append(
            test_record(
                f"{res.name}:{'mean_vs_zero' if one_sample else 'diff_mean'}",
                h,
                res,
                eff,
                "cohens_d_one_sample" if one_sample else "hedges_g",
            )
        )
        out.metrics += _descriptive(s, cfg, h, res)
        out.warnings += stats.sample_size_warnings(
            res.n_treatment,
            res.n_baseline,
            alpha=cfg.alpha,
            effective_divisor=1.0 if cfg.overlap == "non_overlapping" else float(h),
            label=f"h={h}",
        )
        if cfg.overlap == "none" and h > 1:
            out.warnings.append(
                f"h={h}: overlapping {h}-bar labels analysed without overlap correction; "
                "p-values are anti-conservative"
            )
        for sp in splits:
            m, w = _split_stability(s, cfg, h, sp, res)
            out.metrics += m
            out.warnings += w
    apply_correction(out.tests, cfg.correction, cfg.alpha)
    out.sample_size = len(used_rows)
    return out


def _descriptive(s: _Sample, cfg: AnalysisConfig, h: int, res: TestResult) -> list[MetricRow]:
    x = s.values[s.treat]
    y = s.values[~s.treat]
    rows = [
        ("n_treatment", float(x.size)),
        ("n_baseline", float(y.size)),
        ("mean_treatment", float(x.mean()) if x.size else None),
        ("mean_baseline", float(y.mean()) if y.size else None),
        ("median_treatment", float(np.median(x)) if x.size else None),
        ("median_baseline", float(np.median(y)) if y.size else None),
        ("std_treatment", float(x.std(ddof=1)) if x.size > 1 else None),
        ("std_baseline", float(y.std(ddof=1)) if y.size > 1 else None),
        ("diff_mean", res.diff),
        ("primary_ci_low", res.ci_low),
        ("primary_ci_high", res.ci_high),
        ("primary_p_value", res.p_value),
    ]
    sd = (
        stats.pooled_sd(x, y)
        if not s.one_sample
        else (float(x.std(ddof=1)) if x.size > 1 else None)
    )
    if sd and res.ci_low is not None and res.ci_high is not None:
        # primary CI (overlap-aware) expressed in standardised units, used by decision rules
        rows += [("effect_ci_low", res.ci_low / sd), ("effect_ci_high", res.ci_high / sd)]
    if not s.one_sample and x.size > 1 and y.size > 1:
        block = (
            None
            if cfg.overlap == "non_overlapping"
            else stats.default_block_length(s.values.size, h)
        )
        lo, hi = stats.bootstrap_ci(
            stats.median_diff,
            x,
            y,
            seed=(cfg.seed or 0) + 7919 * h,
            n_boot=min(cfg.n_boot, 1000),
            ci_level=cfg.ci_level,
            block_length=block,
        )
        rows += [
            ("median_diff", stats.median_diff(x, y)),
            ("median_diff_ci_low", lo),
            ("median_diff_ci_high", hi),
            ("hedges_g", stats.hedges_g(x, y)),
            ("cohens_d", stats.cohens_d(x, y)),
        ]
        # secondary tests on a non-overlapping subsample (independent observations)
        nov = stats.non_overlapping_mask(s.positions, h) if h > 1 else np.ones_like(s.treat)
        xs, ys = s.values[s.treat & nov], s.values[~s.treat & nov]
        w = stats.welch_t_test(xs, ys, cfg.alternative, cfg.ci_level)
        mw = stats.mann_whitney(xs, ys, cfg.alternative, cfg.ci_level)
        rows += [
            ("secondary_welch_p_nonoverlap", w.p_value),
            ("secondary_mann_whitney_p_nonoverlap", mw.p_value),
            ("secondary_rank_biserial_nonoverlap", mw.details.get("rank_biserial")),
            ("n_treatment_nonoverlap", float(xs.size)),
            ("n_baseline_nonoverlap", float(ys.size)),
        ]
        eff_div = 1.0 if cfg.overlap == "non_overlapping" else float(h)
        rows.append(
            (
                "min_detectable_d",
                stats.min_detectable_effect(x.size / eff_div, y.size / eff_div, cfg.alpha),
            )
        )
    return [MetricRow(m, h, "", _clean(v)) for m, v in rows]


def _split_stability(
    s: _Sample, cfg: AnalysisConfig, h: int, split: str, overall: TestResult
) -> tuple[list[MetricRow], list[str]]:
    keys = s.groups[split]
    rows: list[MetricRow] = []
    warnings: list[str] = []
    usable: list[str] = []
    signs: list[float] = []
    for i, g in enumerate(sorted(set(keys.tolist()))):
        part = _subset(s, keys == g)
        nt, nb = int(part.treat.sum()), int((~part.treat).sum())
        grp = f"{split}={g}"
        rows += [
            MetricRow("split.n_treatment", h, grp, float(nt)),
            MetricRow("split.n_baseline", h, grp, float(nb)),
        ]
        if nt < MIN_GROUP_N or (not s.one_sample and nb < MIN_GROUP_N):
            continue
        r = _primary(part, cfg, h, seed_offset=1000 + i)
        usable.append(g)
        if r.diff is not None:
            signs.append(math.copysign(1.0, r.diff) if r.diff != 0 else 0.0)
        rows += [
            MetricRow("split.diff_mean", h, grp, _clean(r.diff)),
            MetricRow("split.p_value", h, grp, _clean(r.p_value)),
            MetricRow("split.effect_size", h, grp, _clean(_effect(part))),
        ]
    if overall.diff is not None and signs:
        sign = math.copysign(1.0, overall.diff)
        consistency = sum(1 for x in signs if x == sign) / len(signs)
        rows.append(MetricRow("stability.sign_consistency", h, split, consistency))
    rows.append(MetricRow("stability.groups_tested", h, split, float(len(usable))))
    # leave-one-group-out: does a single group drive significance?
    if overall.p_value is not None and overall.p_value <= cfg.alpha and len(usable) >= 2:
        worst = 0.0
        for i, g in enumerate(usable):
            rest = _subset(s, keys != g)
            r = _primary(rest, cfg, h, seed_offset=2000 + i)
            p = r.p_value if r.p_value is not None else 1.0
            same_sign = (
                r.diff is not None and overall.diff is not None and (r.diff * overall.diff > 0)
            )
            if not same_sign:
                p = 1.0
            worst = max(worst, p)
            if p > cfg.alpha:
                warnings.append(f"h={h}: result depends on {split}={g} (p={p:.3g} without it)")
        rows.append(MetricRow("stability.loo_max_p", h, split, worst))
    return rows, warnings


# ------------------------------------------------------------------ regression/correlation
def analyze_regression(
    af: AnalysisFrame, condition: str, cfg: AnalysisConfig, correlation: bool = False
) -> AnalysisOutput:
    """``label_h ~ 1 + features`` (HAC SEs) or Pearson correlation of the first feature with
    the label (HAC t-stat). ``condition`` (or ``true``) restricts the sample."""
    if cfg.overlap == "block_bootstrap":
        raise AnalysisConfigError("regression/correlation support newey_west/non_overlapping")
    frame = af.frame
    feats = list(af.feature_columns)
    if not feats:
        raise AnalysisConfigError("regression/correlation needs at least one feature")
    if correlation:
        feats = feats[:1]
    restrict = (
        pl.lit(True)
        if condition.strip() in ("", "true", "True")
        else (to_expr(condition).fill_null(False) & condition_valid(condition))
    )
    out = AnalysisOutput()
    used: set[int] = set()
    for h, col in sorted(af.label_columns.items()):
        sub = frame.filter(
            restrict
            & pl.col(col).is_not_null()
            & pl.all_horizontal([pl.col(f).is_not_null() for f in feats])
        ).sort("open_time")
        if cfg.overlap == "non_overlapping":
            sub = sub.filter(pl.col("bar_number") % h == 0)
        used.update(sub["bar_number"].to_list())
        y = sub[col].cast(pl.Float64).to_numpy()
        lags = h - 1 if cfg.overlap == "newey_west" else 0
        if correlation:
            x = sub[feats[0]].cast(pl.Float64).to_numpy()
            res = stats.hac_correlation(x, y, lags, cfg.alternative, cfg.ci_level)
            out.tests.append(test_record(f"pearson_hac:{feats[0]}", h, res, res.diff, "pearson_r"))
            continue
        if sub.height <= len(feats) + 2:
            raise AnalysisConfigError(f"h={h}: too few observations ({sub.height})")
        xmat = np.column_stack(
            [np.ones(sub.height)] + [sub[f].cast(pl.Float64).to_numpy() for f in feats]
        )
        reg = stats.ols_hac(y, xmat, lags)
        q = float(norm.ppf(0.5 + cfg.ci_level / 2))
        sd_y = float(y.std(ddof=1)) if y.size > 1 else 0.0
        for j, f in enumerate(feats, start=1):
            b, se, z = float(reg.params[j]), float(reg.se[j]), float(reg.tvalues[j])
            sd_x = float(xmat[:, j].std(ddof=1))
            p = stats.p_from_z(z, cfg.alternative) if math.isfinite(z) else None
            tr = TestResult(
                "ols_hac",
                _clean(z),
                p,
                b,
                b - q * se,
                b + q * se,
                cfg.ci_level,
                int(y.size),
                0,
                float(y.mean()) if y.size else None,
                None,
            )
            std_beta = b * sd_x / sd_y if sd_y > 0 else None
            out.tests.append(test_record(f"ols_hac:{f}", h, tr, std_beta, "standardized_beta"))
        out.metrics.append(MetricRow("r_squared", h, "", reg.r2))
        out.metrics.append(MetricRow("nobs", h, "", float(reg.nobs)))
    for t in out.tests:
        out.warnings += stats.sample_size_warnings(
            t["n_treatment"], 0, alpha=cfg.alpha, label=f"h={t['horizon_bars']}"
        )
    apply_correction(out.tests, cfg.correction, cfg.alpha)
    out.sample_size = len(used)
    return out
