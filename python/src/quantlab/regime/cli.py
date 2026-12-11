"""``quantlab regime ...`` commands.

* ``classify``       classify ``[start, end)`` with a model; stores observations, transitions and
                     ``MarketRegime`` contracts unless ``--no-store``.
* ``latest``         classify (and store/publish) the most recent closed candle, print the contract.
* ``compare-models`` compute several models on the same data and print a comparison report.
* ``stats``          performance/stability report of *stored* observations.

Dates: ``YYYY-MM-DD`` or ISO-8601 with an explicit offset; bare dates are UTC midnight.
Exit codes: 0 ok, 1 no data / nothing found, 2 invalid input.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import polars as pl

from quantlab.common.config import load_settings
from quantlab.common.datasets import DatasetStore
from quantlab.common.db import connect
from quantlab.common.timeutils import interval_delta, last_closed_open_time, parse_utc, system_clock
from quantlab.contracts import to_payload
from quantlab.market import loader
from quantlab.regime.analysis import compare_models, evaluate
from quantlab.regime.classify import MODEL_NAMES, model_spec
from quantlab.regime.data import load_inputs
from quantlab.regime.service import compute, run_classification
from quantlab.regime.statmodels import default_stat_config
from quantlab.regime.store import latest_regime, load_observations

DEFAULT_INSTRUMENT = "binance:usdm_perp:BTCUSDT"


def _time(value: str) -> datetime:
    try:
        if len(value) == 10:
            return datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=UTC)
        return parse_utc(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid time {value!r}: {exc}") from None


def _print(obj: Any) -> None:
    print(json.dumps(obj, indent=2, sort_keys=True, default=str))


def _stat_config(args: argparse.Namespace, model: str) -> Any:
    if model == "rules":
        return None
    cfg = default_stat_config(model)
    if getattr(args, "seed", None) is not None:
        cfg = replace(cfg, seed=args.seed)
    return cfg


def _cmd_classify(args: argparse.Namespace) -> int:
    settings = load_settings()
    store = DatasetStore(settings.data_dir)
    end = args.end or system_clock()
    with connect(settings.database_url) as conn:
        try:
            run = run_classification(
                conn,
                store,
                args.instrument,
                args.timeframe,
                args.model,
                args.start,
                end,
                persist=not args.no_store,
                publish=not args.no_contracts,
                stat_config=_stat_config(args, args.model),
            )
        except loader.DatasetNotFoundError as exc:
            print(f"no data: {exc}", file=sys.stderr)
            return 1
        conn.commit()
    w = run.window
    out = {
        "run_id": run.run_id if not args.no_store else None,
        "model": run.result.model.ref(),
        "params_hash": run.result.model.params_hash,
        "instrument": args.instrument,
        "timeframe": args.timeframe,
        "rows": w.height,
        "first": str(w["close_time"].min()) if w.height else None,
        "last": str(w["close_time"].max()) if w.height else None,
        "counts": run.counts,
        "unavailable_inputs": run.inputs_unavailable,
        "stability": evaluate(w, args.timeframe)["stability"] if w.height else None,
    }
    if args.output:
        cols = [c for c in w.columns if c not in ("is_missing",)]
        w.select(cols).write_parquet(args.output)
        out["output"] = args.output
    _print(out)
    return 0


def _cmd_latest(args: argparse.Namespace) -> int:
    settings = load_settings()
    with connect(settings.database_url) as conn:
        if args.stored:
            spec = model_spec(args.model, stat_config=_stat_config(args, args.model))
            reg = latest_regime(conn, args.instrument, args.timeframe, spec.model_id)
            if reg is None:
                print("no stored regime", file=sys.stderr)
                return 1
            _print(to_payload(reg))
            return 0
        store = DatasetStore(settings.data_dir)
        now = system_clock()
        try:
            candles = loader.load_candles(conn, store, args.instrument, args.timeframe, as_of=now)
        except loader.DatasetNotFoundError as exc:
            print(f"no data: {exc}", file=sys.stderr)
            return 1
        if candles.height == 0:
            print("no closed candles", file=sys.stderr)
            return 1
        last_open: datetime = candles["open_time"].max()  # type: ignore[assignment]
        if last_open < last_closed_open_time(now, args.timeframe):
            print(
                f"warning: latest stored candle opened {last_open} (data not current)",
                file=sys.stderr,
            )
        run = run_classification(
            conn,
            store,
            args.instrument,
            args.timeframe,
            args.model,
            last_open,
            last_open + interval_delta(args.timeframe),
            persist=not args.no_store,
            publish=not args.no_store,
            now=now,
            stat_config=_stat_config(args, args.model),
        )
        conn.commit()
        if run.window.height == 0:
            print("latest candle could not be classified", file=sys.stderr)
            return 1
        reg = (
            latest_regime(conn, args.instrument, args.timeframe, run.result.model.model_id)
            if not args.no_store
            else None
        )
    if reg is not None:
        _print(to_payload(reg))
    else:
        row = run.window.row(-1, named=True)
        _print({k: row[k] for k in run.window.columns})
    return 0


def _cmd_compare(args: argparse.Namespace) -> int:
    settings = load_settings()
    store = DatasetStore(settings.data_dir)
    end = args.end or system_clock()
    models = [m.strip() for m in args.models.split(",") if m.strip()]
    bad = [m for m in models if m not in MODEL_NAMES]
    if bad:
        print(f"unknown models {bad}", file=sys.stderr)
        return 2
    with connect(settings.database_url) as conn:
        try:
            inputs = load_inputs(conn, store, args.instrument, args.timeframe, end=end)
        except loader.DatasetNotFoundError as exc:
            print(f"no data: {exc}", file=sys.stderr)
            return 1
        frames: dict[str, pl.DataFrame] = {}
        specs: dict[str, Any] = {}
        refits: dict[str, Any] = {}
        for m in models:
            if args.store:
                run = run_classification(
                    conn,
                    store,
                    args.instrument,
                    args.timeframe,
                    m,
                    args.start,
                    end,
                    inputs=inputs,
                    publish=not args.no_contracts,
                    stat_config=_stat_config(args, m),
                )
                res = run.result
                conn.commit()
            else:
                res = compute(inputs, m, stat_config=_stat_config(args, m))
            frames[m] = res.frame.filter(
                (pl.col("open_time") >= args.start) & (pl.col("open_time") < end)
            )
            specs[m] = {**res.model.ref(), "params_hash": res.model.params_hash}
            if "refits" in res.diagnostics:
                refits[m] = res.diagnostics["refits"]
    report = {
        "instrument": args.instrument,
        "timeframe": args.timeframe,
        "context_timeframe": inputs.context_timeframe,
        "window": {"start": str(args.start), "end": str(end)},
        "sources": inputs.sources,
        "unavailable_inputs": inputs.unavailable,
        "models": specs,
        "comparison": compare_models(
            frames, args.timeframe, reference="rules" if "rules" in frames else models[0]
        ),
        "per_model": {m: evaluate(f, args.timeframe) for m, f in frames.items()},
        "refits": refits if args.verbose else {m: len(r) for m, r in refits.items()},
    }
    if args.output:
        Path(args.output).write_text(json.dumps(report, indent=2, sort_keys=True, default=str))
        print(f"report written to {args.output}")
    else:
        _print(report)
    return 0


def _cmd_stats(args: argparse.Namespace) -> int:
    settings = load_settings()
    store = DatasetStore(settings.data_dir)
    spec = model_spec(args.model, stat_config=_stat_config(args, args.model))
    with connect(settings.database_url) as conn:
        obs = load_observations(
            conn,
            args.instrument,
            args.timeframe,
            spec.model_id,
            args.model_version,
            args.start,
            args.end,
        )
        if obs.height == 0:
            print("no stored observations", file=sys.stderr)
            return 1
        candles = loader.load_candles(conn, store, args.instrument, args.timeframe)
    frame = obs.join(candles.select("open_time", "close"), on="open_time", how="left")
    report = {"model_id": spec.model_id, "rows": frame.height, **evaluate(frame, args.timeframe)}
    if args.output:
        Path(args.output).write_text(json.dumps(report, indent=2, sort_keys=True, default=str))
        print(f"report written to {args.output}")
    else:
        _print(report)
    return 0


def _common(p: argparse.ArgumentParser, model: bool = True) -> None:
    p.add_argument(
        "--instrument", default=DEFAULT_INSTRUMENT, help="e.g. binance:usdm_perp:BTCUSDT"
    )
    p.add_argument("--timeframe", default="1h", choices=["5m", "15m", "1h", "4h"])
    if model:
        p.add_argument("--model", default="rules", choices=MODEL_NAMES)
    p.add_argument("--seed", type=int, default=None, help="seed for statistical models (custom id)")


def register(subparsers: Any) -> None:
    regime = subparsers.add_parser("regime", help="Engine 04 - market regime classification")
    sub = regime.add_subparsers(dest="regime_command", required=True)

    p = sub.add_parser("classify", help="classify closed candles in [start, end)")
    _common(p)
    p.add_argument("--start", type=_time, required=True)
    p.add_argument("--end", type=_time, default=None, help="default: now")
    p.add_argument("--no-store", action="store_true", help="compute only, write nothing")
    p.add_argument(
        "--no-contracts", action="store_true", help="store rows but skip MarketRegime contracts"
    )
    p.add_argument("--output", help="also write the classified window to this Parquet file")
    p.set_defaults(func=_cmd_classify)

    p = sub.add_parser("latest", help="classify + publish the latest closed candle")
    _common(p)
    p.add_argument("--stored", action="store_true", help="only read the latest stored regime")
    p.add_argument("--no-store", action="store_true")
    p.set_defaults(func=_cmd_latest)

    p = sub.add_parser("compare-models", help="compare rules/kmeans/gmm/hmm on the same data")
    _common(p, model=False)
    p.add_argument("--start", type=_time, required=True)
    p.add_argument("--end", type=_time, default=None)
    p.add_argument("--models", default=",".join(MODEL_NAMES))
    p.add_argument("--store", action="store_true", help="also store each model's observations")
    p.add_argument("--no-contracts", action="store_true")
    p.add_argument("--verbose", action="store_true", help="include per-refit diagnostics")
    p.add_argument("--output", help="write the JSON report to this file")
    p.set_defaults(func=_cmd_compare)

    p = sub.add_parser("stats", help="performance/stability report of stored observations")
    _common(p)
    p.add_argument("--model-version", default=None)
    p.add_argument("--start", type=_time, default=None)
    p.add_argument("--end", type=_time, default=None)
    p.add_argument("--output")
    p.set_defaults(func=_cmd_stats)
