# ADR 0006 - Minimal dependencies for V1

* Status: accepted (2026-12-11)

## Decision
* Backtesting: in-house vectorized engine (exploration) + event-driven simulator (execution
  realism) sharing one cost model (`quantlab.sim`), instead of VectorBT (heavy numba
  dependency, opaque cost semantics).
* Experiment tracking: PostgreSQL tables (`experiments`, `experiment_runs`, `experiment_metrics`)
  with dataset hashes and code commits, instead of an MLflow server. MLflow can be added as an
  exporter later without changing records.
* ML: scikit-learn only; XGBoost/PyTorch are deferred until a baseline justifies them (plan §2.2).
* No Redis, Prometheus/Grafana, Kubernetes in V1. Structured JSON logs + `DataQualityReport`
  and health endpoints instead.
* TS lint/format: Biome (single dev dependency) instead of ESLint+Prettier.
