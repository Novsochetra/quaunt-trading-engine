"""Dataset selection and loading for experiments (immutable, hash-verified dataset versions).

Experiments reference datasets as ``DatasetRef`` (id, version, SHA-256, uri). Dataset ids follow
Engine 01's naming ``<kind>.<venue>.<market_type>.<symbol>[.<suffix>]``; the role of each dataset
in an experiment is derived from it:

* ``candles.*.<timeframe>`` with the experiment's market type and timeframe -> primary candles,
* ``candles.*.<coarser timeframe>`` -> higher-timeframe context (``h4_*`` / ``d1_*`` features),
* ``open_interest.*`` -> open interest, ``funding_rates.*`` -> funding.

Reading always verifies the content hash (:meth:`DatasetStore.read`), so an experiment can only
run on exactly the data it was registered with.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import polars as pl
import psycopg

from quantlab.common.datasets import DatasetStore
from quantlab.contracts.generated.experiment_definition_schema import ExperimentDefinition
from quantlab.research.frames import MarketInputs

SUPPORTED_KINDS = ("candles", "open_interest", "funding_rates")


class DatasetSelectionError(ValueError):
    pass


@dataclass(frozen=True)
class DatasetId:
    kind: str
    venue: str
    market_type: str
    symbol: str
    suffix: str | None


def parse_dataset_id(dataset_id: str) -> DatasetId:
    parts = dataset_id.split(".")
    if len(parts) not in (4, 5):
        raise DatasetSelectionError(f"unrecognised dataset id {dataset_id!r}")
    return DatasetId(parts[0], parts[1], parts[2], parts[3], parts[4] if len(parts) == 5 else None)


def resolve_dataset_refs(
    conn: psycopg.Connection[Any],
    store: DatasetStore,
    datasets: list[str | dict[str, Any]],
) -> list[dict[str, Any]]:
    """Turn ``'id'`` / ``'id@version'`` / ``{'dataset_id', 'dataset_version'?}`` into immutable
    ``DatasetRef`` payloads (latest version when no version is given - pinned at
    registration time)."""
    out: list[dict[str, Any]] = []
    for d in datasets:
        if isinstance(d, str):
            ds_id, _, ver = d.partition("@")
            version = int(ver) if ver else None
        else:
            ds_id, version = d["dataset_id"], d.get("dataset_version")
            if d.get("content_hash") and d.get("uri") and version is not None:
                out.append(
                    {
                        "dataset_id": ds_id,
                        "dataset_version": int(version),
                        "content_hash": d["content_hash"],
                        "uri": d["uri"],
                    }
                )
                continue
        stored = store.get(conn, ds_id, version)
        if stored is None:
            raise DatasetSelectionError(
                f"dataset {ds_id}{'' if version is None else f'@{version}'} not registered"
            )
        out.append(stored.ref())
    return out


def classify_datasets(defn: ExperimentDefinition) -> dict[str, list[dict[str, Any]]]:
    """Role -> dataset refs (``primary``, ``context:<tf>``, ``open_interest``, ``funding``)."""
    roles: dict[str, list[dict[str, Any]]] = {}
    inst = defn.instrument
    for ref in defn.datasets:
        r = ref.model_dump(mode="json")
        did = parse_dataset_id(r["dataset_id"])
        if did.kind not in SUPPORTED_KINDS:
            raise DatasetSelectionError(f"unsupported dataset kind {did.kind!r}")
        if did.symbol != inst.symbol:
            raise DatasetSelectionError(f"{r['dataset_id']}: symbol differs from instrument")
        if did.kind == "candles":
            if did.suffix == defn.timeframe and did.market_type == inst.market_type:
                role = "primary"
            elif did.suffix == defn.timeframe:
                raise DatasetSelectionError(
                    f"{r['dataset_id']}: base-timeframe candles of another market type"
                )
            else:
                role = f"context:{did.suffix}"
        elif did.kind == "open_interest":
            role = "open_interest"
        else:
            role = "funding"
        roles.setdefault(role, []).append(r)
    for role, refs in roles.items():
        if len(refs) > 1:
            raise DatasetSelectionError(f"ambiguous datasets for role {role}: {refs}")
    if "primary" not in roles:
        raise DatasetSelectionError(
            f"no {inst.market_type} {defn.timeframe} candle dataset for {inst.symbol}"
        )
    return roles


def load_inputs(
    store: DatasetStore, defn: ExperimentDefinition, extra: pl.DataFrame | None = None
) -> MarketInputs:
    """Read (hash-verified) every dataset of the definition into :class:`MarketInputs`."""
    roles = classify_datasets(defn)

    def read(role: str) -> pl.DataFrame | None:
        refs = roles.get(role)
        return None if not refs else store.read(refs[0])

    primary = read("primary")
    assert primary is not None
    context = {
        role.split(":", 1)[1]: store.read(refs[0])
        for role, refs in roles.items()
        if role.startswith("context:")
    }
    return MarketInputs(
        timeframe=defn.timeframe,
        candles=primary,
        context_candles=context,
        open_interest=read("open_interest"),
        funding=read("funding"),
        extra=extra,
    )
