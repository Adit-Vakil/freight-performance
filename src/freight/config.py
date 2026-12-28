"""Configuration loading: YAML defaults, optional overlay file, dotted CLI overrides, DATABASE_URL env."""

from __future__ import annotations

import copy
import os
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG = PROJECT_ROOT / "config" / "default.yaml"


def _deep_merge(base: dict, overlay: dict) -> dict:
    out = copy.deepcopy(base)
    for key, value in overlay.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def _set_dotted(cfg: dict, dotted: str, raw_value: str) -> None:
    keys = dotted.split(".")
    node = cfg
    for key in keys[:-1]:
        node = node.setdefault(key, {})
    node[keys[-1]] = yaml.safe_load(raw_value)


@dataclass
class Config:
    """Resolved run configuration. `raw` keeps the merged dict for saving alongside outputs."""

    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def seed(self) -> int:
        return int(self.raw["seed"])

    @property
    def start_date(self) -> date:
        return _to_date(self.raw["start_date"])

    @property
    def end_date(self) -> date:
        return _to_date(self.raw["end_date"])

    @property
    def snapshot_at(self) -> datetime:
        """Moment the source extract was taken (UTC, naive)."""
        d = self.end_date + timedelta(days=int(self.raw.get("snapshot_lag_days", 1)))
        return datetime(d.year, d.month, d.day)

    @property
    def n_shipments(self) -> int:
        return int(self.raw["n_shipments"])

    @property
    def errors(self) -> dict[str, float]:
        return {k: float(v) for k, v in self.raw.get("errors", {}).items()}

    @property
    def validation(self) -> dict[str, float]:
        return self.raw.get("validation", {})

    @property
    def forecast(self) -> dict[str, Any]:
        return self.raw.get("forecast", {})

    @property
    def database_url(self) -> str:
        return os.environ.get("DATABASE_URL") or self.raw["database_url"]

    def path(self, key: str) -> Path:
        p = Path(self.raw["paths"][key])
        return p if p.is_absolute() else PROJECT_ROOT / p


def _to_date(value: Any) -> date:
    if isinstance(value, date):
        return value
    return datetime.strptime(str(value), "%Y-%m-%d").date()


def load_config(overlay: str | Path | None = None, overrides: list[str] | None = None) -> Config:
    """Load default.yaml, merge an optional overlay YAML, then apply `key.sub=value` overrides."""
    with open(DEFAULT_CONFIG) as fh:
        cfg = yaml.safe_load(fh)
    if overlay:
        with open(overlay) as fh:
            cfg = _deep_merge(cfg, yaml.safe_load(fh) or {})
    for item in overrides or []:
        key, _, value = item.partition("=")
        _set_dotted(cfg, key.strip(), value)
    if _to_date(cfg["end_date"]) <= _to_date(cfg["start_date"]):
        raise ValueError("end_date must be after start_date")
    return Config(raw=cfg)
