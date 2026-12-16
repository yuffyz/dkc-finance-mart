"""Decide, per entity, whether this run backfills or reads incrementally.

The schedules always send mode "auto". Nobody flips a flag after the first
load: the entity's state row decides.

    no state row / status pending  ->  backfill (all history)
    status incremental             ->  incremental from the watermark
    run input mode "full"          ->  backfill again (named entities only)
    registry mode "full"           ->  full reload every run

The switch to "incremental" is written by the Step Functions commit step, only
after merge and quality pass. A failed first batch therefore leaves the entity
pending and the next run simply backfills again.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from .registry import EntitySpec

BACKFILL = "backfill"
INCREMENTAL = "incremental"
FULL = "full"

PENDING = "pending"

# Overlap subtracted from the run's QBO server time when committing a watermark.
WATERMARK_OVERLAP = timedelta(minutes=15)

# CDC looks back 30 days. Older than this and deletes are found by an ID sweep.
CDC_MAX_AGE = timedelta(days=29)


@dataclass(frozen=True)
class Plan:
    entity: str
    path: str                     # backfill | incremental | full
    since: str | None             # incremental: LastUpdatedTime lower bound (ISO)
    cdc_since: str | None         # read deletes from /cdc since this time, or None
    id_sweep: bool                # snapshot all live Ids so merge can find deletes


def parse_qbo_time(value: str) -> datetime:
    """QBO timestamps are ISO-8601 with offset, e.g. 2026-12-15T20:50:52.262-08:00."""
    return datetime.fromisoformat(value)


def format_qbo_time(value: datetime) -> str:
    return value.isoformat(timespec="seconds")


def next_watermark(server_time: str) -> str:
    """Watermark committed for this run: QBO's clock at run start, minus overlap.

    Not the newest LastUpdatedTime seen. On a multi-page scan a record edited
    after its page was read would fall behind a later maximum and never be
    re-read. Starting the next run from this run's start re-reads anything
    touched while it ran; MERGE makes the overlap harmless.
    """
    return format_qbo_time(parse_qbo_time(server_time) - WATERMARK_OVERLAP)


def plan_entity(
    spec: EntitySpec,
    state: dict | None,
    *,
    requested_mode: str,
    server_time: str,
    id_sweep: bool = False,
) -> Plan:
    if requested_mode not in ("auto", "full"):
        raise ValueError(f"mode must be 'auto' or 'full', got {requested_mode!r}")

    if spec.mode == FULL:
        # A full reload replaces the table, which handles deletes by itself.
        return Plan(spec.name, FULL, since=None, cdc_since=None, id_sweep=False)

    state = state or {}
    status = state.get("status") or PENDING
    watermark = state.get("watermark")

    if requested_mode == "full" or status != INCREMENTAL or not watermark:
        # Backfill overwrites the table, so deletes before now are handled too.
        return Plan(spec.name, BACKFILL, since=None, cdc_since=None, id_sweep=False)

    cdc_since: str | None = None
    sweep = id_sweep
    if spec.cdc_deletes:
        cdc_wm = state.get("cdc_watermark") or watermark
        age = parse_qbo_time(server_time) - parse_qbo_time(cdc_wm)
        if age > CDC_MAX_AGE:
            # CDC can no longer see that far back. Fall back to the sweep.
            sweep = True
        else:
            cdc_since = cdc_wm
    return Plan(spec.name, INCREMENTAL, since=watermark, cdc_since=cdc_since, id_sweep=sweep)
