"""Aspire API records -> flat silver rows. Pure Python, no Spark, no network.

Aspire collections are wide (Opportunities has 122 fields) and gain fields over
time, so columns are derived from the data instead of hand-written per entity
like the QBO flattener:

  field names      CamelCase -> snake_case (InvoiceID -> invoice_id)
  types            decided once, when a column first appears, then fixed by the
                   Iceberg table: the existing table's type always wins
                     bool                         -> boolean
                     integer field named ...ID    -> bigint
                     other numbers                -> decimal(18,6)
                     ISO date-time strings        -> timestamp (UTC; Aspire sends Z)
                     objects / arrays             -> string (JSON)
                     everything else              -> string
                   a column that is null in its first batch is typed by name
  nested arrays    listed under `children` in the registry -> child tables, one
                   row per element, keyed by _parent_id; other arrays stay JSON
  audit            _raw (the full record), _run_id, _extracted_at, is_deleted, deleted_at
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable

from ..values import _MICRO, to_bool, to_decimal, to_timestamp

NUMBER = "decimal(18,6)"

AUDIT_COLUMNS: list[tuple[str, str]] = [
    ("_raw", "string"),
    ("_run_id", "string"),
    ("_extracted_at", "timestamp"),
    ("is_deleted", "boolean"),
    ("deleted_at", "timestamp"),
]
CHILD_AUDIT_COLUMNS: list[tuple[str, str]] = [("_run_id", "string"), ("_extracted_at", "timestamp")]
PARENT_COLUMN = "_parent_id"
AUDIT_NAMES = {c for c, _ in AUDIT_COLUMNS} | {PARENT_COLUMN}

BRONZE_COLUMNS: list[tuple[str, str]] = [
    ("entity", "string"),
    ("id", "string"),
    ("updated_at", "string"),
    ("op", "string"),
    ("payload", "string"),
    ("extracted_at", "timestamp"),
    ("run_id", "string"),
]

_TIMESTAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}")
_CAMEL_1 = re.compile(r"([A-Z]+)([A-Z][a-z])")
_CAMEL_2 = re.compile(r"([a-z0-9])([A-Z])")


def snake(name: str) -> str:
    """InvoiceID -> invoice_id, GEOLocationLatitude -> geo_location_latitude, OTHours -> ot_hours."""
    s = _CAMEL_1.sub(r"\1_\2", name)
    s = _CAMEL_2.sub(r"\1_\2", s)
    return re.sub(r"[^0-9a-zA-Z]+", "_", s).strip("_").lower()


def _is_id(field: str) -> bool:
    return field.endswith("ID") or field.endswith("Id") or field == "Id"


def type_by_name(field: str) -> str:
    """Type for a column whose first batch is all null."""
    if _is_id(field):
        return "bigint"
    if "Date" in field or field.endswith("Time"):
        return "timestamp"
    if field == "Active" or re.match(r"^(Is|Has|Allow|Show|Prompt|Prevent)[A-Z]", field):
        return "boolean"
    return "string"


def infer_type(field: str, values: Iterable[Any]) -> str:
    seen: set[str] = set()
    for v in values:
        if v is None:
            continue
        if isinstance(v, bool):
            seen.add("bool")
        elif isinstance(v, int):
            seen.add("int")
        elif isinstance(v, float):
            seen.add("float")
        elif isinstance(v, str):
            seen.add("ts" if _TIMESTAMP.match(v) else "str")
        else:
            seen.add("json")
    if not seen:
        return type_by_name(field)
    if seen == {"bool"}:
        return "boolean"
    if seen == {"int"} and _is_id(field):
        return "bigint"
    if seen <= {"int", "float"}:
        return NUMBER
    if seen == {"ts"}:
        return "timestamp"
    return "string"


@dataclass(frozen=True)
class Col:
    name: str          # silver column
    type: str          # Spark SQL type
    source: str | None  # API field, or None for audit / absent fields


def _sources(records: list[dict], skip: set[str], reserved: set[str]) -> dict[str, str]:
    """{snake column: API field} in first-seen order. The first spelling wins
    (Aspire mixes LastModifiedByUserID and LastModifiedByUserId)."""
    sources: dict[str, str] = {}
    for r in records:
        for f in r:
            col = snake(f)
            if f not in skip and col not in reserved and col not in sources:
                sources[col] = f
    return sources


def _new_columns(records: list[dict], sources: dict[str, str], known: set[str]) -> list[Col]:
    return [Col(col, infer_type(f, (r.get(f) for r in records)), f)
            for col, f in sources.items() if col not in known]


def header_columns(key: list[str], children: Iterable[str], records: list[dict],
                   existing: dict[str, str] | None = None) -> list[Col]:
    """Every column of a header table, in table order.

    A new table: key column(s), fields in API order, audit columns. An existing
    table: its columns in its own order, then columns new in this batch, which
    is exactly where ALTER TABLE ADD COLUMNS puts them, so positional INSERTs line up.
    """
    sources = _sources(records, set(children), AUDIT_NAMES)
    key_cols = {snake(k): k for k in key}
    if existing:
        cols = [Col(n, t, None if n in AUDIT_NAMES else sources.get(n, key_cols.get(n)))
                for n, t in existing.items()]
        return cols + _new_columns(records, sources, set(existing))
    fields = _new_columns(records, sources, set(key_cols))
    keys = [Col(c, "bigint", k) for c, k in key_cols.items()]
    return keys + fields + [Col(n, t, None) for n, t in AUDIT_COLUMNS]


def child_columns(items: list[dict], existing: dict[str, str] | None = None) -> list[Col]:
    reserved = {PARENT_COLUMN} | {c for c, _ in CHILD_AUDIT_COLUMNS}
    sources = _sources(items, set(), reserved)
    if existing:
        cols = [Col(n, t, None if n in reserved else sources.get(n)) for n, t in existing.items()]
        return cols + _new_columns(items, sources, set(existing))
    return ([Col(PARENT_COLUMN, "bigint", None)] + _new_columns(items, sources, set())
            + [Col(n, t, None) for n, t in CHILD_AUDIT_COLUMNS])


def schema(cols: list[Col]) -> list[tuple[str, str]]:
    return [(c.name, c.type) for c in cols]


# -- values ------------------------------------------------------------------------

class Unconvertible(ValueError):
    pass


def convert(value: Any, typ: str) -> Any:
    """Cast one API value to the column's Spark type. Raises Unconvertible on a mismatch."""
    if value is None:
        return None
    t = typ.lower()
    if t == "string":
        if isinstance(value, (dict, list)):
            return json.dumps(value, separators=(",", ":"), default=str)
        if isinstance(value, bool):
            return "true" if value else "false"
        return str(value)
    if t == "boolean":
        if isinstance(value, bool) or str(value).lower() in {"true", "false"}:
            return to_bool(value)
        raise Unconvertible(value)
    if t in {"bigint", "int", "integer"}:
        if isinstance(value, bool):
            raise Unconvertible(value)
        if isinstance(value, int):
            return value
        if isinstance(value, float) and value.is_integer():
            return int(value)
        if isinstance(value, str) and re.fullmatch(r"-?\d+", value.strip()):
            return int(value)
        raise Unconvertible(value)
    if t.startswith("decimal"):
        if isinstance(value, bool):
            raise Unconvertible(value)
        out = to_decimal(value, _MICRO)
        if out is None:
            raise Unconvertible(value)
        return out
    if t == "timestamp":
        out = to_timestamp(value)
        if out is None:
            raise Unconvertible(value)
        return out
    if t == "double":
        return float(value)
    raise Unconvertible(f"unsupported column type {typ}")


class Stats:
    """Counts values that did not fit their column (written as null, kept in _raw)."""

    def __init__(self):
        self.bad: dict[str, int] = {}

    def add(self, col: str) -> None:
        self.bad[col] = self.bad.get(col, 0) + 1


def _cast(col: Col, value: Any, stats: Stats | None) -> Any:
    try:
        return convert(value, col.type)
    except (Unconvertible, ValueError, TypeError):
        if stats is not None:
            stats.add(col.name)
        return None


def header_row(cols: list[Col], envelope: dict, stats: Stats | None = None) -> tuple:
    payload = envelope["payload"]
    audit = {
        "_raw": json.dumps(payload, separators=(",", ":"), default=str),
        "_run_id": envelope["run_id"],
        "_extracted_at": to_timestamp(envelope["extracted_at"]),
        "is_deleted": False,
        "deleted_at": None,
    }
    return tuple(audit[c.name] if c.name in audit else
                 (_cast(c, payload.get(c.source), stats) if c.source else None) for c in cols)


def child_rows(cols: list[Col], field: str, envelope: dict, parent_key: str,
               stats: Stats | None = None) -> list[tuple]:
    payload = envelope["payload"]
    parent = convert(payload.get(parent_key), "bigint")
    audit = {
        PARENT_COLUMN: parent,
        "_run_id": envelope["run_id"],
        "_extracted_at": to_timestamp(envelope["extracted_at"]),
    }
    return [
        tuple(audit[c.name] if c.name in audit else
              (_cast(c, item.get(c.source), stats) if c.source else None) for c in cols)
        for item in (payload.get(field) or [])
        if isinstance(item, dict)
    ]


def bronze_row(envelope: dict) -> tuple:
    return (
        envelope["entity"],
        envelope["id"],
        envelope.get("updated_at"),
        envelope["op"],
        json.dumps(envelope["payload"], separators=(",", ":"), default=str),
        to_timestamp(envelope["extracted_at"]),
        envelope["run_id"],
    )


def latest(envelopes: Iterable[dict]) -> list[dict]:
    """One envelope per id; a later one in the run (or a newer updated_at) wins."""
    best: dict[str, dict] = {}
    floor = datetime.min.replace(tzinfo=timezone.utc)
    for env in envelopes:
        cur = best.get(env["id"])
        if cur is None or (to_timestamp(env.get("updated_at")) or floor) >= (
                to_timestamp(cur.get("updated_at")) or floor):
            best[env["id"]] = env
    return list(best.values())
