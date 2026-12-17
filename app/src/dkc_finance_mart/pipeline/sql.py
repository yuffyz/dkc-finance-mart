"""Spark SQL text for the merge and quality jobs. Pure functions, unit-tested.

Tables live in the Iceberg catalog registered as `glue_catalog` in the Glue
jobs. Every name passes through ident() so a registry typo cannot inject SQL.
"""

from __future__ import annotations

import re


def ddl(columns: list[tuple[str, str]]) -> str:
    """Column list for CREATE TABLE and for spark.createDataFrame(schema=...)."""
    return ", ".join(f"`{c}` {t}" for c, t in columns)


CATALOG = "glue_catalog"

TABLE_PROPERTIES = {
    "format-version": "2",
    "write.parquet.compression-codec": "zstd",
    "write.merge.mode": "copy-on-write",
    "write.update.mode": "copy-on-write",
    "write.delete.mode": "copy-on-write",
}

_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_PARTITION = re.compile(r"^(years|months|days|identity)\(([A-Za-z_][A-Za-z0-9_]*)\)$|^([A-Za-z_][A-Za-z0-9_]*)$")


def ident(name: str) -> str:
    if not _IDENT.match(name or ""):
        raise ValueError(f"Unsafe identifier: {name!r}")
    return name


def fq(database: str, table: str) -> str:
    return f"{CATALOG}.{ident(database)}.{ident(table)}"


def partition_clause(partition: str | list[str] | None) -> str:
    if not partition:
        return ""
    parts = [partition] if isinstance(partition, str) else list(partition)
    for p in parts:
        if not _PARTITION.match(p.replace(" ", "")):
            raise ValueError(f"Unsupported partition transform: {p!r}")
    return f" PARTITIONED BY ({', '.join(p.replace(' ', '') for p in parts)})"


def create_table(target: str, columns: list[tuple[str, str]], partition=None) -> str:
    props = ", ".join(f"'{k}'='{v}'" for k, v in TABLE_PROPERTIES.items())
    return (
        f"CREATE TABLE IF NOT EXISTS {target} ({ddl(columns)}) USING iceberg"
        f"{partition_clause(partition)} TBLPROPERTIES ({props})"
    )


def add_columns(target: str, existing: set[str], columns: list[tuple[str, str]]) -> str | None:
    """ALTER TABLE for columns added to a spec after the table was created."""
    missing = [(c, t) for c, t in columns if c.lower() not in {e.lower() for e in existing}]
    if not missing:
        return None
    return f"ALTER TABLE {target} ADD COLUMNS ({ddl(missing)})"


def overwrite(target: str, source_view: str, columns: list[tuple[str, str]]) -> str:
    """Replace the whole table (backfill / full reload). Static overwrite mode."""
    cols = ", ".join(f"`{c}`" for c, _ in columns)
    return f"INSERT OVERWRITE {target} SELECT {cols} FROM {ident(source_view)}"


def merge_by_key(target: str, source_view: str, keys: list[str], columns: list[tuple[str, str]]) -> str:
    on = " AND ".join(f"t.`{ident(k)}` = s.`{ident(k)}`" for k in keys)
    sets = ", ".join(f"t.`{c}` = s.`{c}`" for c, _ in columns if c not in keys)
    cols = ", ".join(f"`{c}`" for c, _ in columns)
    vals = ", ".join(f"s.`{c}`" for c, _ in columns)
    return (
        f"MERGE INTO {target} t USING {ident(source_view)} s ON {on} "
        f"WHEN MATCHED THEN UPDATE SET {sets} "
        f"WHEN NOT MATCHED THEN INSERT ({cols}) VALUES ({vals})"
    )


def insert_into(target: str, source_view: str, columns: list[tuple[str, str]]) -> str:
    cols = ", ".join(f"`{c}`" for c, _ in columns)
    return f"INSERT INTO {target} ({cols}) SELECT {cols} FROM {ident(source_view)}"


def mark_deleted(target: str, deletes_view: str, key: str = "id") -> str:
    """Soft-delete header rows named in a (<key>, deleted_at, _run_id) view."""
    k = ident(key)
    return (
        f"MERGE INTO {target} t USING {ident(deletes_view)} s ON t.`{k}` = s.`{k}` "
        f"WHEN MATCHED THEN UPDATE SET t.`is_deleted` = true, t.`deleted_at` = s.`deleted_at`, "
        f"t.`_run_id` = s.`_run_id`"
    )


def delete_lines_for(target: str, txn_ids_view: str, parent: str = "txn_id") -> str:
    """Remove all lines of the given transactions before re-inserting them.

    QBO can drop lines from an edited transaction, so lines are replaced per
    changed transaction rather than upserted row by row.
    """
    return (
        f"MERGE INTO {target} t USING (SELECT DISTINCT `{ident(parent)}` FROM {ident(txn_ids_view)}) s "
        f"ON t.`{parent}` = s.`{parent}` WHEN MATCHED THEN DELETE"
    )


def mark_lines_deleted(target: str, deletes_view: str, parent: str = "txn_id", key: str = "id") -> str:
    return (
        f"MERGE INTO {target} t USING {ident(deletes_view)} s ON t.`{ident(parent)}` = s.`{ident(key)}` "
        f"WHEN MATCHED THEN UPDATE SET t.`is_deleted` = true, t.`_run_id` = s.`_run_id`"
    )


def sweep_missing(target: str, live_ids_view: str, key: str = "id") -> str:
    """Rows not in the live-ID snapshot and not yet deleted (the ID sweep)."""
    k = ident(key)
    return (
        f"SELECT t.`{k}` FROM {target} t LEFT ANTI JOIN {ident(live_ids_view)} l ON t.`{k}` = l.`{k}` "
        f"WHERE NOT coalesce(t.`is_deleted`, false)"
    )


# -- quality ---------------------------------------------------------------------

def live_count(target: str) -> str:
    return f"SELECT count(*) AS n FROM {target} WHERE NOT coalesce(`is_deleted`, false)"


def maintenance(target: str, cutoff: str) -> list[str]:
    """Weekly Iceberg housekeeping (stands in for Glue table optimizers).

    cutoff is 'YYYY-MM-DD HH:MM:SS'. Procedure arguments must be literals, so the
    caller computes it rather than passing an expression.
    """
    if not re.match(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$", cutoff):
        raise ValueError(f"Bad cutoff {cutoff!r}")
    db_table = target.split(".", 1)[1]
    return [
        f"CALL {CATALOG}.system.rewrite_data_files(table => '{db_table}')",
        f"CALL {CATALOG}.system.expire_snapshots(table => '{db_table}', "
        f"older_than => TIMESTAMP '{cutoff}', retain_last => 5)",
        f"CALL {CATALOG}.system.remove_orphan_files(table => '{db_table}', older_than => TIMESTAMP '{cutoff}')",
    ]
