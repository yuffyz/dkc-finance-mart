"""Load pipeline/qbo/config/qbo_entities.yml: which QBO entities to ingest and how."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import yaml

from ...connectors.config import REPO_ROOT, ConfigError

DEFAULT_REGISTRY = REPO_ROOT / "pipeline" / "qbo" / "config" / "qbo_entities.yml"

MODES = {"incremental", "full"}


@dataclass(frozen=True)
class EntitySpec:
    name: str                       # QBO entity name, e.g. "JournalEntry"
    table: str                      # silver table name, e.g. "journal_entry"
    mode: str = "incremental"       # incremental | full
    lines: bool = False
    partition: str | None = None    # Iceberg transform, e.g. "years(txn_date)"
    cdc_deletes: bool = False
    drop_fields: tuple[str, ...] = field(default_factory=tuple)
    include_inactive: bool = False  # add `Active IN (true, false)` to every query
    enabled: bool = True

    @property
    def line_table(self) -> str | None:
        return f"{self.table}_line" if self.lines else None


def load_registry(path: str | Path = DEFAULT_REGISTRY) -> dict[str, EntitySpec]:
    """Return {entity name: spec} for every registered entity, enabled or not."""
    path = Path(path)
    if not path.exists():
        raise ConfigError(f"Entity registry not found: {path}")
    raw = yaml.safe_load(path.read_text()) or {}
    entities = raw.get("entities") or {}

    specs: dict[str, EntitySpec] = {}
    tables: set[str] = set()
    for name, cfg in entities.items():
        cfg = dict(cfg or {})
        if "table" not in cfg:
            raise ConfigError(f"{name}: 'table' is required in {path}")
        mode = cfg.get("mode", "incremental")
        if mode not in MODES:
            raise ConfigError(f"{name}: mode must be one of {sorted(MODES)}, got {mode!r}")
        spec = EntitySpec(
            name=name,
            table=cfg["table"],
            mode=mode,
            lines=bool(cfg.get("lines", False)),
            partition=cfg.get("partition"),
            cdc_deletes=bool(cfg.get("cdc_deletes", False)),
            drop_fields=tuple(cfg.get("drop_fields") or ()),
            include_inactive=bool(cfg.get("include_inactive", False)),
            enabled=bool(cfg.get("enabled", True)),
        )
        if spec.table in tables:
            raise ConfigError(f"{name}: table {spec.table!r} is used twice in {path}")
        tables.add(spec.table)
        specs[name] = spec
    return specs


def select(specs: dict[str, EntitySpec], requested: list[str] | None) -> list[EntitySpec]:
    """Enabled specs, optionally narrowed to `requested` names (empty = all).

    Asking for a disabled or unknown entity by name is an error rather than a
    silent skip: a smoke test that names an entity expects it to run.
    """
    if not requested:
        return [s for s in specs.values() if s.enabled]
    missing = [n for n in requested if n not in specs]
    if missing:
        raise ConfigError(f"Unknown entities requested: {missing}")
    disabled = [n for n in requested if not specs[n].enabled]
    if disabled:
        raise ConfigError(f"Requested entities are disabled in the registry: {disabled}")
    return [specs[n] for n in requested]
