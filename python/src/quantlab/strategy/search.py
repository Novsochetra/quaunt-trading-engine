"""Parameter research: grid / seeded random search with every trial recorded.

* Each trial is a stored backtest run (``purpose='param_search'``, no Parquet artifacts by
  default - deterministic and re-runnable from its request) and a ``parameter_trials`` row,
  including failed trials.
* :func:`parameter_trial_count` = number of distinct parameter sets ever evaluated for a
  strategy id (all versions, searches and ad-hoc override runs). It feeds
  ``StrategyCandidate.parameter_trials`` (multiple-testing awareness).
* A search **never** changes the strategy. Adopting parameters requires an explicit
  :func:`adopt_parameters` call with a ``change_reason``; it creates a new version whose changed
  parameters cite the search (``research_ref = 'parameter_search:<id>'``) and the trial count.
"""

from __future__ import annotations

import itertools
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

import numpy as np
import psycopg
from psycopg.types.json import Jsonb

from quantlab.common.datasets import DatasetStore
from quantlab.common.hashing import new_id
from quantlab.contracts.generated.strategy_specification_schema import StrategySpecification
from quantlab.sim import CostModel
from quantlab.strategy.backtest import Engine
from quantlab.strategy.base import ParamValue
from quantlab.strategy.data import StrategyData, load_strategy_data
from quantlab.strategy.registry import derive_version, parse_actor, require_spec
from quantlab.strategy.runs import BacktestRunFailedError, build_request, execute
from quantlab.strategy.spec import SpecValidationError, effective_params, params_hash

Method = Literal["grid", "random"]


@dataclass(frozen=True)
class Trial:
    index: int
    params: dict[str, ParamValue]
    run_id: str | None
    status: str
    objective_value: float | None
    metrics: dict[str, Any] | None
    error: str | None = None


@dataclass(frozen=True)
class SearchSummary:
    search_id: str
    strategy_id: str
    version: str
    method: Method
    objective: str
    trials: list[Trial]
    total_trials_for_strategy: int

    def ranked(self) -> list[Trial]:
        """Completed trials by objective (descending). Informational only - nothing is
        selected or applied automatically."""
        ok = [t for t in self.trials if t.objective_value is not None]
        return sorted(ok, key=lambda t: -(t.objective_value or 0.0))


def grid_points(space: Mapping[str, Sequence[ParamValue]]) -> list[dict[str, ParamValue]]:
    names = sorted(space)
    return [
        dict(zip(names, combo, strict=True))
        for combo in itertools.product(*(space[n] for n in names))
    ]


def random_points(
    space: Mapping[str, Sequence[ParamValue]], n_trials: int, seed: int
) -> list[dict[str, ParamValue]]:
    """``n_trials`` distinct grid points drawn without replacement with ``default_rng(seed)``."""
    pts = grid_points(space)
    rng = np.random.default_rng(seed)
    pick = rng.choice(len(pts), size=min(n_trials, len(pts)), replace=False)
    return [pts[int(i)] for i in pick]


def run_search(  # noqa: PLR0917
    conn: psycopg.Connection[Any],
    store: DatasetStore,
    spec: StrategySpecification,
    space: Mapping[str, Sequence[ParamValue]],
    start: datetime,
    end: datetime,
    *,
    method: Method = "grid",
    n_trials: int | None = None,
    seed: int | None = None,
    engine: Engine = "vectorized",
    costs: CostModel | None = None,
    initial_capital: float = 100_000.0,
    objective: str = "sharpe",
    actor: str = "system:engine05",
    data: StrategyData | None = None,
) -> SearchSummary:
    parse_actor(actor)
    require_spec(conn, spec.strategy_id, spec.version)
    known = {p.name for p in spec.parameters}
    unknown = [n for n in space if n not in known]
    if unknown:
        raise SpecValidationError(f"unknown parameters in search space: {unknown}")
    if method == "random":
        if seed is None or n_trials is None:
            raise ValueError("random search needs an explicit seed and n_trials")
        points = random_points(space, n_trials, seed)
    else:
        points = grid_points(space)
    if not points:
        raise ValueError("empty search space")
    search_id = new_id("ps")
    with conn.transaction():
        conn.execute(
            """INSERT INTO parameter_searches (search_id, strategy_id, version, method, space,
                   random_seed, engine, time_start, time_end, objective, status, created_by)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'running',%s)""",
            (
                search_id,
                spec.strategy_id,
                spec.version,
                method,
                Jsonb({k: list(v) for k, v in space.items()}),
                seed,
                engine,
                start,
                end,
                objective,
                actor,
            ),
        )
    if data is None:
        data = load_strategy_data(conn, store, spec, end=end)
    trials: list[Trial] = []
    for i, point in enumerate(points):
        overrides = [
            {
                "name": k,
                "value": v,
                "rationale": f"parameter search {search_id} trial {i}",
                "research_ref": None,
            }
            for k, v in sorted(point.items())
        ]
        full = effective_params(spec, overrides)
        req = build_request(
            spec,
            data,
            start,
            end,
            engine=engine,
            costs=costs,
            initial_capital=initial_capital,
            overrides=overrides,
            random_seed=seed,
            notes=f"parameter search {search_id} trial {i}",
        )
        try:
            run = execute(
                conn,
                store,
                req,
                data=data,
                purpose="param_search",
                actor=actor,
                store_artifacts=False,
                store_signals=False,
                param_search_id=search_id,
            )
            metrics = run.result.metrics
            val = metrics.get(objective)
            trial = Trial(
                i, point, run.run_id, "completed", None if val is None else float(val), metrics
            )
        except BacktestRunFailedError as exc:
            trial = Trial(i, point, exc.run_id, "failed", None, None, exc.error)
        with conn.transaction():
            conn.execute(
                """INSERT INTO parameter_trials (search_id, trial_index, params, params_hash, run_id,
                       status, objective_value, metrics, error)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (
                    search_id,
                    i,
                    Jsonb(point),
                    params_hash(full),
                    trial.run_id,
                    trial.status,
                    trial.objective_value,
                    Jsonb(trial.metrics) if trial.metrics else None,
                    trial.error,
                ),
            )
        trials.append(trial)
    with conn.transaction():
        conn.execute(
            """UPDATE parameter_searches SET status='completed', n_trials=%s, finished_at=now()
               WHERE search_id=%s""",
            (len(trials), search_id),
        )
    return SearchSummary(
        search_id,
        spec.strategy_id,
        spec.version,
        method,
        objective,
        trials,
        parameter_trial_count(conn, spec.strategy_id),
    )


def parameter_trial_count(conn: psycopg.Connection[Any], strategy_id: str) -> int:
    """Distinct parameter sets evaluated for ``strategy_id`` (>= 1)."""
    row = conn.execute(
        """SELECT count(DISTINCT h) AS n FROM (
               SELECT params_hash AS h FROM backtest_runs WHERE strategy_id=%s AND params_hash <> ''
               UNION
               SELECT t.params_hash FROM parameter_trials t JOIN parameter_searches s USING (search_id)
               WHERE s.strategy_id=%s) x""",
        (strategy_id, strategy_id),
    ).fetchone()
    return max(1, int(row["n"])) if row is not None else 1


def adopt_parameters(  # noqa: PLR0917
    conn: psycopg.Connection[Any],
    strategy_id: str,
    from_version: str,
    new_version: str,
    params: Mapping[str, ParamValue],
    change_reason: str,
    actor: str,
    search_id: str,
) -> StrategySpecification:
    """Explicitly create a new version with ``params`` taken from search ``search_id``."""
    row = conn.execute(
        "SELECT strategy_id, version FROM parameter_searches WHERE search_id=%s", (search_id,)
    ).fetchone()
    if row is None or row["strategy_id"] != strategy_id:
        raise ValueError(f"search {search_id} does not belong to {strategy_id}")
    n = parameter_trial_count(conn, strategy_id)
    changes = {
        name: (
            value,
            f"adopted from parameter search {search_id} by {actor} ({n} parameter sets evaluated "
            f"for {strategy_id} - multiple-testing risk): {change_reason}",
            f"parameter_search:{search_id}",
        )
        for name, value in params.items()
    }
    return derive_version(
        conn,
        strategy_id,
        from_version,
        new_version,
        change_reason,
        actor,
        parameter_changes=changes,
    )
