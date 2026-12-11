"""Statistical regime models (Engine 04, module 3): k-means, Gaussian mixture, Gaussian HMM.

All models are fit **walk-forward** and only ever predict forward:

* Anchor ``a`` = first usable feature row of the frame (after warm-up). Refit points are
  ``r_k = a + train_bars + k * refit_every``; the model fitted at ``r_k`` uses only usable rows
  in ``[max(a, r_k - train_bars), r_k)`` (rolling window) and predicts rows ``[r_k, r_{k+1})``.
  Rows before the first refit are ``unknown``. Refits with fewer than ``min_train_rows`` usable
  training rows leave their block ``unknown``.
* Standardisation (mean/std) is computed on the training rows only.
* The state -> label mapping is deterministic and computed from the fitted state means (in
  original feature units), i.e. from training data only: mean trend score (average of the base
  and context trend scores) >= ``trend_threshold`` -> bullish, <= -threshold -> bearish, else
  sideways; mean ``rv_zscore`` >= 0 -> high-vol bucket else low; ``volatility_state`` high/low
  beyond +-``vol_threshold`` else normal; momentum likewise with ``momentum_threshold``. No
  forward returns are used, so nothing from the prediction block can leak into the mapping.
* The HMM is evaluated with the **forward filter** ``P(s_t | x_1..x_t)``, run from the start of
  the training window through the prediction block - never Viterbi or forward-backward.
* Every estimator is seeded (``seed``) and the outputs are reproducible.

Confidence: GMM/HMM -> posterior probability mass of the emitted label (sum over states mapped
to it); k-means -> uncalibrated assignment margin ``1 - d1/d2``. ``confidence_calibrated`` is
always false: latent regimes have no observable ground truth to calibrate against.
"""

from __future__ import annotations

import warnings
from dataclasses import asdict, dataclass, field, replace
from typing import Any

import numpy as np
import polars as pl
from hmmlearn.hmm import GaussianHMM
from scipy.special import logsumexp
from scipy.stats import multivariate_normal
from sklearn.cluster import KMeans
from sklearn.mixture import GaussianMixture
from threadpoolctl import threadpool_limits  # type: ignore[import-untyped]

from quantlab.regime.features import MOMENTUM, RV_Z, TREND_BASE, TREND_CTX, FeatureConfig
from quantlab.regime.labels import UNKNOWN, LiquidityThresholds, ModelSpec, assemble, combine_label
from quantlab.regime.rules import UNK, dwell_filter

MODEL_VERSION = "1.0.0"
STAT_FEATURES: tuple[str, ...] = (TREND_BASE, TREND_CTX, MOMENTUM, RV_Z)
STAT_MODEL_TYPES = ("kmeans", "gmm", "hmm")


@dataclass(frozen=True)
class StatConfig:
    model_type: str
    n_states: int = 6
    train_bars: int = 4380  # rolling ~6 months of 1h bars
    min_train_rows: int = 2000
    refit_every: int = 720  # refit every ~30 days
    seed: int = 7
    min_dwell: int = 3
    trend_threshold: float = 0.5
    vol_threshold: float = 0.25
    momentum_threshold: float = 0.25
    max_iter: int = 200
    liquidity: LiquidityThresholds = field(default_factory=LiquidityThresholds)

    def __post_init__(self) -> None:
        if self.model_type not in STAT_MODEL_TYPES:
            raise ValueError(f"model_type must be one of {STAT_MODEL_TYPES}")
        if self.n_states < 2 or self.refit_every < 1 or self.min_dwell < 1:
            raise ValueError("invalid StatConfig")
        if self.min_train_rows > self.train_bars:
            raise ValueError("min_train_rows > train_bars")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def default_stat_config(model_type: str, **overrides: Any) -> StatConfig:
    base = StatConfig(model_type=model_type, n_states=4 if model_type == "hmm" else 6)
    return replace(base, **overrides)


def stat_model_spec(cfg: StatConfig, feature_cfg: FeatureConfig) -> ModelSpec:
    params = {
        "model": cfg.to_dict(),
        "features": feature_cfg.to_dict(),
        "inputs": list(STAT_FEATURES),
    }
    model_type = cfg.model_type
    spec = ModelSpec(
        f"regime_{model_type}", MODEL_VERSION, model_type, params, f"walk-forward {model_type}"
    )
    if cfg == default_stat_config(model_type) and feature_cfg == FeatureConfig():
        return spec
    return replace(spec, model_id=f"regime_{model_type}_custom_{spec.params_hash[:10]}")


@dataclass(frozen=True)
class StateMap:
    trend: list[int]  # +1/0/-1 per state
    vol: list[int]
    bucket: list[int]
    momentum: list[int]
    labels: list[str]


def map_states(means: np.ndarray, cfg: StatConfig) -> StateMap:
    """Deterministic state -> regime mapping from state means (original feature units)."""

    def tern(x: float, thr: float) -> int:
        return 1 if x >= thr else (-1 if x <= -thr else 0)

    trend = [tern(float((m[0] + m[1]) / 2), cfg.trend_threshold) for m in means]
    vol = [tern(float(m[3]), cfg.vol_threshold) for m in means]
    bucket = [1 if m[3] >= 0 else -1 for m in means]
    mom = [tern(float(m[2]), cfg.momentum_threshold) for m in means]
    names_t = {1: "bullish", 0: "neutral", -1: "bearish"}
    labels = [
        combine_label(names_t[t], "high" if b == 1 else "low")
        for t, b in zip(trend, bucket, strict=True)
    ]
    return StateMap(trend, vol, bucket, mom, labels)


@dataclass
class _Fit:
    means: np.ndarray  # original units, (K, d)
    mapping: StateMap
    predict: Any  # callable(Z_block_scaled, Z_hist_scaled) -> (state, confidence)
    info: dict[str, Any]


def _fit_kmeans(z: np.ndarray, cfg: StatConfig) -> tuple[np.ndarray, Any, dict[str, Any]]:
    km = KMeans(n_clusters=cfg.n_states, n_init=10, random_state=cfg.seed, max_iter=cfg.max_iter)
    km.fit(z)
    centers = np.asarray(km.cluster_centers_)

    def predict(zb: np.ndarray, _hist: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        d = np.sqrt(((zb[:, None, :] - centers[None, :, :]) ** 2).sum(axis=2))
        order = np.argsort(d, axis=1)
        d1 = np.take_along_axis(d, order[:, :1], axis=1)[:, 0]
        d2 = np.take_along_axis(d, order[:, 1:2], axis=1)[:, 0]
        conf = 1.0 - d1 / np.maximum(d2, 1e-12)
        return order[:, 0], conf

    return centers, predict, {"inertia": float(km.inertia_)}


def _fit_gmm(z: np.ndarray, cfg: StatConfig) -> tuple[np.ndarray, Any, dict[str, Any]]:
    gm = GaussianMixture(
        n_components=cfg.n_states,
        covariance_type="full",
        n_init=3,
        reg_covar=1e-3,
        max_iter=cfg.max_iter,
        random_state=cfg.seed,
    )
    gm.fit(z)

    def predict(zb: np.ndarray, _hist: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        post = np.asarray(gm.predict_proba(zb))
        return post.argmax(axis=1), post

    return (
        np.asarray(gm.means_),
        predict,
        {"converged": bool(gm.converged_), "lower_bound": float(gm.lower_bound_)},
    )


def forward_filter(
    z: np.ndarray,
    startprob: np.ndarray,
    transmat: np.ndarray,
    means: np.ndarray,
    covars: np.ndarray,
) -> np.ndarray:
    """Filtered state probabilities ``P(s_t | x_1..x_t)`` (rows with NaN: prediction step only).

    Causal by construction: row ``t`` depends on rows ``<= t`` only.
    """
    n, k = z.shape[0], startprob.size
    valid = np.isfinite(z).all(axis=1)
    log_b = np.zeros((n, k))
    if valid.any():
        for j in range(k):
            log_b[valid, j] = multivariate_normal.logpdf(
                z[valid], mean=means[j], cov=covars[j], allow_singular=True
            )
    with np.errstate(divide="ignore"):
        log_a = np.log(transmat)
        log_pi = np.log(startprob)
    out = np.empty((n, k))
    prev: np.ndarray | None = None
    for t in range(n):
        prior = log_pi if prev is None else logsumexp(prev[:, None] + log_a, axis=0)
        post = prior + log_b[t] if valid[t] else prior
        post = post - logsumexp(post)
        out[t] = np.exp(post)
        prev = post
    return out


def _fit_hmm(z: np.ndarray, cfg: StatConfig) -> tuple[np.ndarray, Any, dict[str, Any]]:
    model = GaussianHMM(
        n_components=cfg.n_states,
        covariance_type="full",
        n_iter=cfg.max_iter,
        tol=1e-3,
        min_covar=1e-3,
        random_state=cfg.seed,
    )
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        model.fit(z)
    startprob = np.asarray(model.startprob_)
    transmat = np.asarray(model.transmat_)
    means = np.asarray(model.means_)
    covars = np.asarray(model.covars_)

    def predict(zb: np.ndarray, hist: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        # Filter from the start of the training window (past data) through the block.
        post = forward_filter(np.vstack([hist, zb]), startprob, transmat, means, covars)[
            hist.shape[0] :
        ]
        return post.argmax(axis=1), post

    info = {
        "converged": bool(model.monitor_.converged),
        "iterations": int(model.monitor_.iter),
        "transmat_diag": [round(float(x), 6) for x in np.diag(transmat)],
    }
    return means, predict, info


_FITTERS = {"kmeans": _fit_kmeans, "gmm": _fit_gmm, "hmm": _fit_hmm}


@dataclass
class WalkForwardResult:
    frame: pl.DataFrame
    refits: list[dict[str, Any]] = field(default_factory=list)


def classify_statistical(features: pl.DataFrame, cfg: StatConfig) -> WalkForwardResult:
    """Walk-forward classification of a :func:`build_features` frame (see module docstring).

    Native thread pools are limited to one thread while fitting: small problems run much faster
    without OpenMP oversubscription, and single-threaded BLAS keeps results bit-reproducible.
    """
    with threadpool_limits(limits=1):
        return _classify_statistical(features, cfg)


def _classify_statistical(features: pl.DataFrame, cfg: StatConfig) -> WalkForwardResult:
    n = features.height
    x = (
        np.column_stack(
            [features[c].cast(pl.Float64).fill_null(np.nan).to_numpy() for c in STAT_FEATURES]
        )
        if n
        else np.empty((0, len(STAT_FEATURES)))
    ).copy()
    unusable = (
        (features["in_warmup"] | features["is_missing"]).to_numpy() if n else np.empty(0, bool)
    )
    x[unusable] = np.nan
    valid = np.isfinite(x).all(axis=1)
    trend = np.full(n, UNK, dtype=np.int64)
    vol = np.full(n, UNK, dtype=np.int64)
    bucket = np.full(n, UNK, dtype=np.int64)
    mom = np.full(n, UNK, dtype=np.int64)
    conf = np.full(n, np.nan)
    refits: list[dict[str, Any]] = []
    idx_valid = np.flatnonzero(valid)
    times = features["close_time"].to_list() if n else []
    if idx_valid.size:
        a = int(idx_valid[0])
        for r in range(a + cfg.train_bars, n, cfg.refit_every):
            end = min(r + cfg.refit_every, n)
            lo = max(a, r - cfg.train_bars)
            train_rows = np.flatnonzero(valid[lo:r]) + lo
            entry: dict[str, Any] = {
                "refit_index": r,
                "refit_time": str(times[r]),
                "train_start": str(times[lo]),
                "train_end_exclusive": str(times[r]),
                "n_train": int(train_rows.size),
            }
            if train_rows.size < cfg.min_train_rows:
                entry["skipped"] = "insufficient training rows"
                refits.append(entry)
                continue
            mu = x[train_rows].mean(axis=0)
            sd = x[train_rows].std(axis=0, ddof=1)
            sd = np.where(sd > 0, sd, 1.0)
            z_train = (x[train_rows] - mu) / sd
            means_z, predict, info = _FITTERS[cfg.model_type](z_train, cfg)
            means = means_z * sd + mu
            mapping = map_states(means, cfg)
            block = np.arange(r, end)
            zb = (x[block] - mu) / sd
            hist = (x[lo:r] - mu) / sd  # includes NaN rows; only the HMM filter uses it
            if cfg.model_type != "hmm":  # rows with NaN are masked below; HMM filter handles NaN
                zb = np.where(np.isfinite(zb), zb, 0.0)
            state, post = predict(zb, hist)
            ok = valid[block]
            labels_arr = np.array(mapping.labels, dtype=object)
            if cfg.model_type == "kmeans":
                c = post
            else:
                same = labels_arr[None, :] == labels_arr[state][:, None]
                c = (post * same).sum(axis=1)
            st = state[ok]
            rows = block[ok]
            trend[rows] = np.asarray(mapping.trend)[st]
            vol[rows] = np.asarray(mapping.vol)[st]
            bucket[rows] = np.asarray(mapping.bucket)[st]
            mom[rows] = np.asarray(mapping.momentum)[st]
            conf[rows] = c[ok]
            entry.update(info)
            entry["state_labels"] = mapping.labels
            entry["state_means"] = {
                name: [round(float(v), 4) for v in means[:, i]]
                for i, name in enumerate(STAT_FEATURES)
            }
            refits.append(entry)
    names_t = {1: "bullish", 0: "neutral", -1: "bearish", UNK: UNKNOWN}
    names_v = {1: "high", 0: "normal", -1: "low", UNK: UNKNOWN}
    names_m = {1: "positive", 0: "neutral", -1: "negative", UNK: UNKNOWN}
    names_b = {1: "high", -1: "low", UNK: UNKNOWN}

    def m(codes: np.ndarray, names: dict[int, str]) -> np.ndarray:
        return np.array([names[int(v)] for v in codes], dtype=object)

    def lab(t: np.ndarray, b: np.ndarray) -> np.ndarray:
        return np.array([combine_label(a, c) for a, c in zip(t, b, strict=True)], dtype=object)

    d = cfg.min_dwell
    trend_d, bucket_d = m(dwell_filter(trend, d), names_t), m(dwell_filter(bucket, d), names_b)
    frame = assemble(
        features,
        label=lab(trend_d, bucket_d),
        raw_label=lab(m(trend, names_t), m(bucket, names_b)),
        trend=trend_d,
        vol=m(dwell_filter(vol, d), names_v),
        momentum=m(dwell_filter(mom, d), names_m),
        confidence=conf,
        liquidity=cfg.liquidity,
    )
    return WalkForwardResult(frame, refits)
