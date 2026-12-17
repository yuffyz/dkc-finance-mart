"""Load pipeline/aspire/config/aspire_entities.yml: which Aspire collections to ingest and how."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import yaml

from ...connectors.config import REPO_ROOT, ConfigError
from .flatten import snake

DEFAULT_REGISTRY = REPO_ROOT / "pipeline" / "aspire" / "config" / "aspire_entities.yml"

INCREMENTAL = "incremental"
FULL = "full"
MODES = {INCREMENTAL, FULL}


@dataclass(frozen=True)
class EntitySpec:
    name: str                              # API collection, e.g. "Invoices"
    table: str                             # silver table, e.g. "invoice"
    key: tuple[str, ...]                   # API key field, e.g. ("InvoiceID",)
    mode: str = INCREMENTAL
    updated: str | None = None             # change timestamp for incremental reads
    children: dict[str, str] = field(default_factory=dict)   # nested field -> child table
    drop_fields: tuple[str, ...] = ()
    enabled: bool = True

    @property
    def key_field(self) -> str:
        """The single integer key used for keyset paging and the ID sweep."""
        if len(self.key) != 1:
            raise ValueError(f"{self.name} has a composite key {self.key}")
        return self.key[0]

    @property
    def key_columns(self) -> list[str]:
        return [snake(k) for k in self.key]

    def to_manifest(self) -> dict:
        return {
            "entity": self.name,
            "table": self.table,
            "key": list(self.key),
            "key_columns": self.key_columns,
            "children": dict(self.children),
            "mode": self.mode,
        }


def load_registry(path: str | Path = DEFAULT_REGISTRY) -> dict[str, EntitySpec]:
    """{collection name: spec} for every registered collection, enabled or not."""
    path = Path(path)
    if not path.exists():
        raise ConfigError(f"Aspire registry not found: {path}")
    raw = yaml.safe_load(path.read_text()) or {}
    specs: dict[str, EntitySpec] = {}
    tables: set[str] = set()
    for name, cfg in (raw.get("entities") or {}).items():
        cfg = dict(cfg or {})
        for required in ("table", "key"):
            if required not in cfg:
                raise ConfigError(f"{name}: '{required}' is required in {path}")
        if not isinstance(cfg["key"], str):
            raise ConfigError(f"{name}: key must be one integer field (composite keys are not supported)")
        key = (cfg["key"],)
        mode = cfg.get("mode", INCREMENTAL)
        if mode not in MODES:
            raise ConfigError(f"{name}: mode must be one of {sorted(MODES)}, got {mode!r}")
        if mode == INCREMENTAL and not cfg.get("updated"):
            raise ConfigError(f"{name}: incremental mode needs 'updated' (the change timestamp field)")
        children = dict(cfg.get("children") or {})
        spec = EntitySpec(
            name=name,
            table=cfg["table"],
            key=key,
            mode=mode,
            updated=cfg.get("updated"),
            children=children,
            drop_fields=tuple(cfg.get("drop_fields") or ()),
            enabled=bool(cfg.get("enabled", True)),
        )
        for table in [spec.table, *children.values()]:
            if table in tables:
                raise ConfigError(f"{name}: table {table!r} is used twice in {path}")
            tables.add(table)
        specs[name] = spec
    return specs


def select(specs: dict[str, EntitySpec], requested: list[str] | None) -> list[EntitySpec]:
    """Enabled specs, optionally narrowed to `requested` names. Unknown or disabled names are errors."""
    if not requested:
        return [s for s in specs.values() if s.enabled]
    missing = [n for n in requested if n not in specs]
    if missing:
        raise ConfigError(f"Unknown Aspire entities requested: {missing}")
    disabled = [n for n in requested if not specs[n].enabled]
    if disabled:
        raise ConfigError(f"Requested Aspire entities are disabled in the registry: {disabled}")
    return [specs[n] for n in requested]
