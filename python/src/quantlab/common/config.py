"""Runtime configuration loaded from environment variables.

Secrets (API keys) are read from the environment only, never from files in the repository, and
are never logged (see :mod:`quantlab.common.logging`). Live trading is disabled unless
``QUANTLAB_LIVE_TRADING_ENABLED`` is exactly ``"true"`` AND further gates in Engine 06/07 pass.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from quantlab.common.paths import repo_root

DEFAULT_DATABASE_URL = "postgresql://quantlab:quantlab@localhost:5432/quantlab"


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() == "true"


@dataclass(frozen=True)
class Settings:
    database_url: str
    data_dir: Path
    live_trading_enabled: bool
    environment: str
    anthropic_model: str
    log_level: str
    _secrets: dict[str, str] = field(default_factory=dict, repr=False)

    def secret(self, name: str) -> str | None:
        """Return a secret value (e.g. ``ANTHROPIC_API_KEY``) without exposing it in repr/logs."""
        return self._secrets.get(name)


SECRET_ENV_VARS = ("ANTHROPIC_API_KEY", "BINANCE_API_KEY", "BINANCE_API_SECRET")


def load_settings() -> Settings:
    data_dir = Path(os.environ.get("QUANTLAB_DATA_DIR", str(repo_root() / "data")))
    return Settings(
        database_url=os.environ.get("QUANTLAB_DATABASE_URL", DEFAULT_DATABASE_URL),
        data_dir=data_dir,
        live_trading_enabled=_env_bool("QUANTLAB_LIVE_TRADING_ENABLED", False),
        environment=os.environ.get("QUANTLAB_ENV", "development"),
        anthropic_model=os.environ.get("QUANTLAB_ANTHROPIC_MODEL", "claude-opus-5-5"),
        log_level=os.environ.get("QUANTLAB_LOG_LEVEL", "INFO"),
        _secrets={k: v for k in SECRET_ENV_VARS if (v := os.environ.get(k))},
    )
