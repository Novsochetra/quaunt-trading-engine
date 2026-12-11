"""Markdown reports generated **only from stored records** (definitions, results, metrics,
critiques, findings) - every number in a report is read back from the knowledge base."""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from quantlab.common.timeutils import to_iso_z
from quantlab.contracts.generated.experiment_result_schema import ExperimentResult
from quantlab.contracts.generated.research_critique_schema import ResearchCritique
from quantlab.research import repository as repo
from quantlab.research.analysis import MetricRow
from quantlab.research.repository import Conn, ResearchStateError

KEY_METRICS = (
    "n_treatment",
    "n_baseline",
    "mean_treatment",
    "mean_baseline",
    "median_treatment",
    "median_baseline",
    "median_diff",
    "median_diff_ci_low",
    "median_diff_ci_high",
    "hedges_g",
    "effect_ci_low",
    "effect_ci_high",
    "min_detectable_d",
    "secondary_welch_p_nonoverlap",
    "secondary_mann_whitney_p_nonoverlap",
    "stability.sign_consistency",
    "stability.loo_max_p",
)


def _f(x: Any, spec: str = ".4g") -> str:
    if x is None:
        return "n/a"
    if isinstance(x, bool):
        return "yes" if x else "no"
    if isinstance(x, float):
        return format(x, spec)
    return str(x)


def _table(headers: list[str], rows: list[list[str]]) -> list[str]:
    out = ["| " + " | ".join(headers) + " |", "|" + "---|" * len(headers)]
    out += ["| " + " | ".join(r) + " |" for r in rows]
    return out


def _critique_lines(crits: list[ResearchCritique]) -> list[str]:
    lines: list[str] = []
    for c in crits:
        lines.append(f"* `{c.critique_id}` ({c.critic}, {c.review_status}): **{c.overall}**")
        lines += [f"  * {i.severity} / {i.category}: {i.description}" for i in c.issues]
    return lines or ["* none"]


def _result_section(conn: Conn, r: ExperimentResult) -> list[str]:
    info = repo.run_info(conn, r.run_id) or {}
    lines = [
        f"### Run `{r.run_id}` - {r.status}",
        "",
        f"* result: `{r.result_id}`; code commit: `{r.code_commit}`",
        f"* started {to_iso_z(r.started_at)}, finished {to_iso_z(r.finished_at)} "
        f"({_f(info.get('duration_ms'))} ms); seed {_f(info.get('random_seed'))}",
        f"* sample size: {r.sample_size}; results hash: `{_f(info.get('results_hash'))}`",
    ]
    if r.error:
        lines.append(f"* **error**: `{r.error}`")
    if r.tests:
        lines += ["", "Primary tests (multiple-testing corrected within the run):", ""]
        lines += _table(
            ["test", "h", "n_t", "n_b", "mean_t", "mean_b", "effect", "CI", "p", "p_adj", "sig"],
            [
                [
                    t.name,
                    str(t.horizon_bars),
                    str(t.n_treatment),
                    str(t.n_baseline),
                    _f(t.treatment_mean),
                    _f(t.baseline_mean),
                    f"{_f(t.effect_size)} ({t.effect_size_name})",
                    f"[{_f(t.ci_low)}, {_f(t.ci_high)}] @{_f(t.ci_level)}",
                    _f(t.p_value),
                    _f(t.p_value_adjusted),
                    _f(t.significant_after_correction),
                ]
                for t in r.tests
            ],
        )
    metrics = repo.metrics_for(conn, r.run_id)
    lines += _metrics_section(metrics)
    if r.warnings:
        lines += ["", "Warnings:", ""] + [f"* {w}" for w in r.warnings]
    lines += [
        "",
        "Critiques:",
        "",
        *_critique_lines(repo.critiques_for(conn, "result", r.result_id)),
    ]
    return lines


def _metrics_section(metrics: list[MetricRow]) -> list[str]:
    if not metrics:
        return []
    overall: dict[int, dict[str, float | None]] = defaultdict(dict)
    splits: dict[tuple[int, str], dict[str, float | None]] = defaultdict(dict)
    for m in metrics:
        if m.group == "":
            overall[m.horizon_bars][m.metric] = m.value
        elif m.metric.startswith("split."):
            splits[(m.horizon_bars, m.group)][m.metric.removeprefix("split.")] = m.value
        else:
            overall[m.horizon_bars][f"{m.metric}[{m.group}]"] = m.value
    lines = ["", "Descriptive and robustness metrics:", ""]
    for h in sorted(overall):
        vals = overall[h]
        shown = [k for k in KEY_METRICS if k in vals]
        shown += sorted(k for k in vals if k not in KEY_METRICS)
        lines.append(f"* h={h}: " + ", ".join(f"{k}={_f(vals[k])}" for k in shown))
    if splits:
        lines += ["", "Period / regime splits:", ""]
        lines += _table(
            ["h", "group", "n_t", "n_b", "diff_mean", "effect", "p"],
            [
                [
                    str(h),
                    g,
                    _f(v.get("n_treatment"), ".0f"),
                    _f(v.get("n_baseline"), ".0f"),
                    _f(v.get("diff_mean")),
                    _f(v.get("effect_size")),
                    _f(v.get("p_value")),
                ]
                for (h, g), v in sorted(splits.items())
            ],
        )
    return lines


def experiment_report(conn: Conn, experiment_id: str) -> str:
    d = repo.get_experiment(conn, experiment_id)
    if d is None:
        raise ResearchStateError(f"unknown experiment {experiment_id}")
    rec = repo.require_hypothesis(conn, d.hypothesis_id)
    h = rec.hypothesis
    st = d.statistical_test
    lines = [
        f"# Experiment `{d.experiment_id}`",
        "",
        f"Hypothesis `{h.hypothesis_id}` (stage **{rec.stage}**): {h.statement}",
        "",
        f"* H0: {h.null_hypothesis}",
        f"* H1: {h.alternative_hypothesis} (expected direction: {h.expected_direction})",
        f"* falsification: {h.falsification_criteria}",
        "",
        "## Pre-registered definition",
        "",
        f"* method: `{d.method}`; instrument: {d.instrument.venue} {d.instrument.market_type} "
        f"{d.instrument.symbol}; timeframe {d.timeframe}",
        f"* period: [{to_iso_z(d.time_range.start)}, {to_iso_z(d.time_range.end)})",
        f"* features: {', '.join(f'`{r.root}`' for r in d.feature_refs) or 'none'}",
        f"* condition (treatment): `{d.condition}`",
        f"* baseline: `{d.baseline}`",
        f"* label: `{d.label_definition}`; horizons (bars): {[x.root for x in d.horizons_bars]}",
        f"* test: `{st.name}` alpha={st.alpha} alternative={st.alternative} "
        f"correction={st.multiple_testing_correction}; overlap handling: "
        f"`{d.overlap_handling}`; seed: {d.random_seed}",
        f"* code: `{d.code_ref}` (registered commit `{d.provenance.code_commit}`)",
    ]
    if d.analysis is not None:
        dr = d.analysis.decision_rule
        lines.append(
            f"* splits: {[s.root for s in d.analysis.split_by]}; bootstrap n="
            f"{d.analysis.n_bootstrap}; CI {d.analysis.ci_level}; decision rule: primary "
            f"horizons {[x.root for x in dr.primary_horizons]}, min effect "
            f"{dr.min_effect_size}, min sign consistency {dr.min_sign_consistency}"
        )
    lines += ["", "Datasets (immutable versions):", ""]
    lines += [
        f"* `{x.dataset_id}` v{x.dataset_version} sha256 `{x.content_hash}`" for x in d.datasets
    ]
    lines += ["", "## Runs", ""]
    results = repo.results_for(conn, experiment_id)
    if not results:
        lines.append("No runs yet.")
    for r in results:
        lines += _result_section(conn, r)
        lines.append("")
    lines += ["## Experiment critiques", ""]
    lines += _critique_lines(repo.critiques_for(conn, "experiment", experiment_id))
    return "\n".join(lines) + "\n"


def finding_report(conn: Conn, finding_id: str) -> str:
    f = repo.get_finding(conn, finding_id)
    if f is None:
        raise ResearchStateError(f"unknown finding {finding_id}")
    rec = repo.require_hypothesis(conn, f.hypothesis_id)
    q = repo.get_question(conn, rec.hypothesis.question_id)
    lines = [
        f"# Finding `{f.finding_id}`: **{f.conclusion.upper()}**",
        "",
        f"* question: {q.title if q else rec.hypothesis.question_id}",
        f"* observation: {q.observation if q else 'n/a'}",
        f"* hypothesis `{f.hypothesis_id}`: {rec.hypothesis.statement}",
        f"* decided by: {f.decided_by.type} `{f.decided_by.id}`; review status "
        f"{f.review_status}; evidence type: **{f.evidence_type}**",
        "* periods tested: "
        + ", ".join(f"[{to_iso_z(p.start)}, {to_iso_z(p.end)})" for p in f.periods_tested),
        f"* regimes tested: {', '.join(f.regimes_tested) or 'none (no regime labels supplied)'}",
        "",
        "## Summary",
        "",
        f.summary,
        "",
        "## Limitations",
        "",
    ]
    lines += [f"* {x}" for x in f.limitations] or ["* none recorded"]
    lines += ["", "## Evidence (stored results)", ""]
    for rid in f.experiment_result_ids:
        r = repo.get_result(conn, rid)
        if r is None:
            lines.append(f"* missing result {rid}")
            continue
        lines.append(f"## Experiment `{r.experiment_id}`")
        lines += _result_section(conn, r)
        lines.append("")
    lines += ["## Finding critiques", ""]
    lines += _critique_lines(repo.critiques_for(conn, "finding", f.finding_id))
    return "\n".join(lines) + "\n"
