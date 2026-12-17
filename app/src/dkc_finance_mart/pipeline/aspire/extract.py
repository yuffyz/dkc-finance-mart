"""Extract Aspire collections to S3 bronze as gzipped JSONL, plus a run manifest.

The only code that talks to Aspire in the pipeline. Serial, in one process. Per
collection it decides the path from the DynamoDB state row:

    no state / requested "full"   backfill     every record, keyset pages on the key
    registry mode full            full         every record, every run
    status incremental            incremental  `<updated> ge <watermark>`, keyset pages

and, for incremental collections, snapshots every live key ($select=<key>)
BEFORE reading changes. The merge soft-deletes rows missing from the snapshot;
the quality gate fails if a snapshotted key is missing from silver (anything
created after the snapshot but before the read is simply extra).

Envelope per record: {"entity", "id", "updated_at", "op", "payload", "extracted_at", "run_id"}

Layout under the lake bucket:
    bronze/aspire/<Entity>/dt=YYYY-MM-DD/run=<run_id>/part-00000.jsonl.gz
    bronze/aspire/<Entity>/dt=YYYY-MM-DD/run=<run_id>/ids.json.gz
    bronze/aspire/_manifests/<run_id>.json

Watermarks in the manifest are committed to DynamoDB by the state machine only
after quality passes.
"""

from __future__ import annotations

import argparse
import gzip
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Iterator

from ..stores import Sink, StateStore
from .registry import FULL, INCREMENTAL, EntitySpec

log = logging.getLogger(__name__)

BACKFILL = "backfill"
PART_SIZE = 50_000
BRONZE_PREFIX = "bronze/aspire"
MANIFEST_PREFIX = f"{BRONZE_PREFIX}/_manifests"
QUALITY_PREFIX = f"{BRONZE_PREFIX}/_quality"


def next_watermark(now: datetime) -> str:
    """Midnight UTC of the day before the run.

    Some change stamps are date-only (WorkTicketTimes.LastModifiedDateTime reads
    2026-12-16T00:00:00Z for an edit made that afternoon), so a watermark with a
    time of day would skip same-day edits. Starting a day early also absorbs a
    stamp written as a local date. Re-reading ~1.5 days of changes is cheap and
    MERGE makes it harmless.
    """
    day = now.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    return (day - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")


def plan_path(spec: EntitySpec, state: dict | None, requested_mode: str) -> tuple[str, str | None]:
    """(path, since) for one collection."""
    if requested_mode not in ("auto", "full"):
        raise ValueError(f"mode must be 'auto' or 'full', got {requested_mode!r}")
    if spec.mode == FULL:
        return FULL, None
    state = state or {}
    if requested_mode == "full" or state.get("status") != INCREMENTAL or not state.get("watermark"):
        return BACKFILL, None
    return INCREMENTAL, state["watermark"]


def iter_records(client, spec: EntitySpec, path: str, since: str | None) -> Iterator[dict]:
    filt = f"{spec.updated} ge {since}" if path == INCREMENTAL else None
    return client.iter_keyset(spec.name, spec.key_field, filt=filt)


def live_keys(client, spec: EntitySpec) -> list[int]:
    key = spec.key_field
    return sorted({r[key] for r in client.iter_keyset(spec.name, key, select=key) if r.get(key) is not None})


def record_id(spec: EntitySpec, record: dict) -> str:
    values = [record.get(k) for k in spec.key]
    if any(v is None for v in values):
        raise ValueError(f"{spec.name} record has no {spec.key}: keys={sorted(record)[:8]}")
    return "|".join(str(v) for v in values)


_INLINE_IMAGE = re.compile(r"data:image/[A-Za-z0-9.+-]+;base64,[A-Za-z0-9+/=\s]+")
IMAGE_PLACEHOLDER = "data:image/omitted"


def strip_inline_images(value):
    """Replace base64 images embedded in rich text with a placeholder, recursively.

    Opportunity proposal descriptions carry pasted images inline (69 of 10,940 at
    the 2026-12-16 probe, up to 18 MB each, 70% of the whole collection's bytes).
    The text is kept; the pictures are not finance data.
    """
    if isinstance(value, str):
        return _INLINE_IMAGE.sub(IMAGE_PLACEHOLDER, value) if "data:image" in value else value
    if isinstance(value, dict):
        return {k: strip_inline_images(v) for k, v in value.items()}
    if isinstance(value, list):
        return [strip_inline_images(v) for v in value]
    return value


def envelope(spec: EntitySpec, record: dict, *, run_id: str, extracted_at: str) -> dict:
    payload = strip_inline_images({k: v for k, v in record.items() if k not in spec.drop_fields})
    return {
        "entity": spec.name,
        "id": record_id(spec, record),
        "updated_at": payload.get(spec.updated) if spec.updated else None,
        "op": "upsert",
        "payload": payload,
        "extracted_at": extracted_at,
        "run_id": run_id,
    }


def _gzip_jsonl(rows: Iterable[dict]) -> bytes:
    text = "".join(json.dumps(r, separators=(",", ":"), default=str) + "\n" for r in rows)
    return gzip.compress(text.encode("utf-8"))


def run_extract(*, client, specs: list[EntitySpec], state_store: StateStore, sink: Sink, bucket: str,
                run_id: str, env: str, mode: str = "auto", now: datetime | None = None) -> dict:
    """Extract every spec and write the manifest. Returns the manifest."""
    now = now or datetime.now(timezone.utc)
    extracted_at = now.isoformat(timespec="seconds")
    dt = now.strftime("%Y-%m-%d")
    watermark = next_watermark(now)
    log.info("Run %s: next watermark %s", run_id, watermark)

    entries: list[dict] = []
    for spec in specs:
        path, since = plan_path(spec, state_store.get(spec.name), mode)
        base = f"{BRONZE_PREFIX}/{spec.name}/dt={dt}/run={run_id}"

        ids_key, live_count = None, None
        if spec.mode == INCREMENTAL:
            # Snapshot first: every key in it existed before the change read began.
            ids = live_keys(client, spec)
            live_count = len(ids)
            ids_key = f"{base}/ids.json.gz"
            sink.put(ids_key, gzip.compress(json.dumps(ids).encode()), "application/gzip")

        envs = [envelope(spec, r, run_id=run_id, extracted_at=extracted_at)
                for r in iter_records(client, spec, path, since)]
        files: list[str] = []
        for i in range(0, len(envs), PART_SIZE):
            key = f"{base}/part-{i // PART_SIZE:05d}.jsonl.gz"
            sink.put(key, _gzip_jsonl(envs[i:i + PART_SIZE]), "application/gzip")
            files.append(key)

        entries.append({
            **spec.to_manifest(),
            "path": path,
            "since": since,
            "files": files,
            "ids_file": ids_key,
            "records": len(envs),
            "live_count": live_count,
            "watermark": watermark,
        })
        log.info("%s: %s since=%s, %d records, %s live keys", spec.name, path, since, len(envs), live_count)

    manifest = {
        "run_id": run_id,
        "env": env,
        "source": "aspire",
        "mode": mode,
        "bucket": bucket,
        "watermark": watermark,
        "extracted_at": extracted_at,
        "entities": entries,
    }
    sink.put(f"{MANIFEST_PREFIX}/{run_id}.json", json.dumps(manifest, indent=1).encode(), "application/json")
    return manifest


# -- local dry run -----------------------------------------------------------------


class LocalSink:
    """Writes the bronze layout under a local directory (dry runs, no AWS)."""

    def __init__(self, root: str | Path):
        self.root = Path(root)

    def put(self, key: str, body: bytes, content_type: str = "") -> None:
        path = self.root / key
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)


class EmptyState:
    def get(self, entity: str) -> dict | None:
        return None


def main(argv: list[str] | None = None) -> int:
    """Backfill-style extract to a local folder with your own Aspire credentials."""
    from ...connectors.aspire.client import AspireClient
    from .registry import load_registry, select

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description="Aspire extract dry run to a local folder (no AWS).")
    parser.add_argument("--out", required=True, help="local directory for the bronze files")
    parser.add_argument("--entities", default="", help="comma list; default all enabled")
    args = parser.parse_args(argv)
    specs = select(load_registry(), [e for e in args.entities.split(",") if e])
    manifest = run_extract(client=AspireClient(), specs=specs, state_store=EmptyState(),
                           sink=LocalSink(args.out), bucket="local", run_id="local", env="local")
    for e in manifest["entities"]:
        print(f"{e['entity']:22} {e['path']:12} {e['records']:>9,} records  live={e['live_count']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
