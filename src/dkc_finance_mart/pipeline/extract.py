"""Extract QBO entities to S3 bronze as gzipped JSONL, plus a run manifest.

This is the only code that talks to Intuit, and it runs serially in one
process that holds the shared API lease (connectors/qbo/lease.py). For each entity it
asks runmode.plan_entity() whether to backfill, read incrementally, or reload,
then writes one envelope per record:

    {"realm_id", "entity", "id", "sync_token", "updated_at", "op",
     "payload", "extracted_at", "run_id"}

op is "upsert" for records returned by a query and "delete" for CDC deletes.

Layout under the lake bucket:
    bronze/qbo/<Entity>/dt=YYYY-MM-DD/run=<run_id>/part-00000.jsonl.gz
    bronze/qbo/<Entity>/dt=YYYY-MM-DD/run=<run_id>/ids.json.gz   (ID sweep)
    bronze/qbo/_manifests/<run_id>.json

The manifest is what Step Functions maps over and what the merge and quality
jobs read. Watermarks in it are committed to DynamoDB only after quality
passes, by the state machine, never by this module.
"""

from __future__ import annotations

import gzip
import json
import logging
from dataclasses import asdict
from datetime import datetime, timezone
from typing import Iterable, Protocol

from .flatten import record_id, scrub, unwrap
from .registry import EntitySpec
from .runmode import BACKFILL, FULL, INCREMENTAL, Plan, next_watermark, plan_entity

log = logging.getLogger(__name__)

PART_SIZE = 50_000
BRONZE_PREFIX = "bronze/qbo"
MANIFEST_PREFIX = f"{BRONZE_PREFIX}/_manifests"


class Sink(Protocol):
    def put(self, key: str, body: bytes, content_type: str = ...) -> None: ...


class StateStore(Protocol):
    def get(self, entity: str) -> dict | None: ...


class S3Sink:
    def __init__(self, bucket: str, client=None):
        if client is None:
            import boto3

            client = boto3.client("s3")
        self.bucket = bucket
        self._s3 = client

    def put(self, key: str, body: bytes, content_type: str = "application/octet-stream") -> None:
        self._s3.put_object(Bucket=self.bucket, Key=key, Body=body, ContentType=content_type)

    def uri(self, key: str) -> str:
        return f"s3://{self.bucket}/{key}"


class DynamoStateStore:
    """Reads qbo-ingest-state-<env>. Writes happen in the state machine."""

    def __init__(self, table: str, client=None):
        if client is None:
            import boto3

            client = boto3.client("dynamodb")
        self.table = table
        self._ddb = client

    def get(self, entity: str) -> dict | None:
        item = self._ddb.get_item(
            TableName=self.table, Key={"entity": {"S": entity}}, ConsistentRead=True
        ).get("Item")
        if not item:
            return None
        return {k: next(iter(v.values())) for k, v in item.items()}


# -- query building ------------------------------------------------------------

def _where(spec: EntitySpec, *clauses: str) -> str:
    parts = list(clauses)
    if spec.include_inactive:
        parts.insert(0, "Active IN (true, false)")
    return f" WHERE {' AND '.join(parts)}" if parts else ""


def build_backfill_page_query(spec: EntitySpec, after_id: str | None) -> str:
    """Keyset page: WHERE Id > last ORDERBY Id (QBO compares Ids numerically).

    Offset paging hits QBO's pagination-offset limit on big entities (found
    live on ExchangeRate, LIST-10418), and rows can shift between pages while
    a long scan runs. Id never changes on edit, so keyset paging is stable.
    """
    clauses = [f"Id > '{after_id}'"] if after_id is not None else []
    return f"SELECT * FROM {spec.name}{_where(spec, *clauses)} ORDERBY Id"


MIN_PAGE_SIZE = 50


def iter_backfill(client, spec: EntitySpec, page_size: int = 1000, max_rows: int = 2_000_000):
    """Yield every record by keyset pages. A page that keeps failing after the
    client's own retries is retried from the same Id at half the size: Aspire's
    monthly summary journal entries carry thousands of lines each."""
    from ..connectors.qbo.client import QBOTransientError

    after: str | None = None
    seen = 0
    while True:
        try:
            page = client.query_page(build_backfill_page_query(spec, after), page_size)
        except QBOTransientError:
            if page_size <= MIN_PAGE_SIZE:
                raise
            page_size = max(MIN_PAGE_SIZE, page_size // 2)
            log.warning("%s: page after Id %s kept failing; retrying with page size %d",
                        spec.name, after, page_size)
            continue
        yield from page
        seen += len(page)
        if len(page) < page_size:
            return
        if seen >= max_rows:
            raise RuntimeError(f"{spec.name}: backfill passed {max_rows} rows; refusing to continue")
        last = page[-1].get("Id")
        if last is None or last == after:
            raise RuntimeError(f"{spec.name}: keyset paging made no progress at Id {after!r}")
        after = str(last)


def build_query(spec: EntitySpec, plan: Plan) -> str:
    if plan.path == BACKFILL:
        return build_backfill_page_query(spec, None)
    if plan.path == INCREMENTAL:
        cond = f"MetaData.LastUpdatedTime >= '{plan.since}'"
        return f"SELECT * FROM {spec.name}{_where(spec, cond)} ORDERBY MetaData.LastUpdatedTime"
    if plan.path == FULL:
        return f"SELECT * FROM {spec.name}{_where(spec)}"
    raise ValueError(f"Unknown path {plan.path!r}")


def build_id_query(spec: EntitySpec) -> str:
    return f"SELECT Id FROM {spec.name}{_where(spec)}"


def cdc_deleted(cdc_body: dict, entity: str) -> list[dict]:
    """Records with status "Deleted" for one entity from a /cdc response."""
    out: list[dict] = []
    for block in cdc_body.get("CDCResponse") or []:
        for qr in block.get("QueryResponse") or []:
            for row in qr.get(entity) or []:
                if str(row.get("status", "")).lower() == "deleted":
                    out.append(row)
    return out


# -- writing -----------------------------------------------------------------------

def _gzip_jsonl(rows: Iterable[dict]) -> bytes:
    text = "".join(json.dumps(r, separators=(",", ":"), default=str) + "\n" for r in rows)
    return gzip.compress(text.encode("utf-8"))


def envelope(spec: EntitySpec, record: dict, *, op: str, realm_id: str, run_id: str, extracted_at: str) -> dict:
    record = unwrap(spec.name, record)
    record = scrub(record, spec.drop_fields)
    return {
        "realm_id": realm_id,
        "entity": spec.name,
        "id": record_id(spec.name, record),
        "sync_token": record.get("SyncToken"),
        "updated_at": (record.get("MetaData") or {}).get("LastUpdatedTime"),
        "op": op,
        "payload": record,
        "extracted_at": extracted_at,
        "run_id": run_id,
    }


def fetch_server_time(client) -> str:
    """QBO's clock, from a cheap call. Every QBO response carries "time"."""
    body = client._get(f"companyinfo/{client.settings.realm_id}")
    stamp = body.get("time") or client.last_server_time
    if not stamp:
        raise RuntimeError("QBO response carried no server time")
    return stamp


def _safe_count(client, spec: EntitySpec) -> int | None:
    try:
        where = "Active IN (true, false)" if spec.include_inactive else ""
        return client.count(spec.name, where)
    except Exception as exc:  # noqa: BLE001 - count is advisory; quality skips None
        log.warning("COUNT(*) failed for %s: %s", spec.name, exc)
        return None


# -- the run -------------------------------------------------------------------

def run_extract(
    *,
    client,
    specs: list[EntitySpec],
    state_store: StateStore,
    sink: Sink,
    bucket: str,
    run_id: str,
    env: str,
    mode: str = "auto",
    id_sweep: bool = False,
    now: datetime | None = None,
) -> dict:
    """Extract every spec and write the manifest. Returns the manifest."""
    now = now or datetime.now(timezone.utc)
    extracted_at = now.isoformat(timespec="seconds")
    dt = now.strftime("%Y-%m-%d")
    realm_id = client.settings.realm_id

    server_time = fetch_server_time(client)
    watermark = next_watermark(server_time)
    log.info("Run %s: QBO server time %s, next watermark %s", run_id, server_time, watermark)

    entries: list[dict] = []
    for spec in specs:
        state = state_store.get(spec.name)
        plan = plan_entity(spec, state, requested_mode=mode, server_time=server_time, id_sweep=id_sweep)
        log.info("%s: %s (since=%s, cdc_since=%s, id_sweep=%s)",
                 spec.name, plan.path, plan.since, plan.cdc_since, plan.id_sweep)

        base = f"{BRONZE_PREFIX}/{spec.name}/dt={dt}/run={run_id}"
        rows = iter_backfill(client, spec) if plan.path == BACKFILL else client.query(build_query(spec, plan))
        envs = [
            envelope(spec, r, op="upsert", realm_id=realm_id, run_id=run_id, extracted_at=extracted_at)
            for r in rows
        ]
        upserts = len(envs)

        if plan.cdc_since:
            body = client.cdc([spec.name], plan.cdc_since)
            for row in cdc_deleted(body, spec.name):
                envs.append(envelope(spec, row, op="delete", realm_id=realm_id, run_id=run_id,
                                     extracted_at=extracted_at))

        files: list[str] = []
        for i in range(0, len(envs), PART_SIZE):
            key = f"{base}/part-{i // PART_SIZE:05d}.jsonl.gz"
            sink.put(key, _gzip_jsonl(envs[i:i + PART_SIZE]), "application/gzip")
            files.append(key)

        ids_key = None
        if plan.id_sweep:
            ids = sorted({str(r["Id"]) for r in client.query(build_id_query(spec)) if "Id" in r})
            ids_key = f"{base}/ids.json.gz"
            sink.put(ids_key, gzip.compress(json.dumps(ids).encode()), "application/gzip")

        entries.append({
            "entity": spec.name,
            "table": spec.table,
            "line_table": spec.line_table,
            "partition": spec.partition,
            "path": plan.path,
            "files": files,
            "ids_file": ids_key,
            "upserts": upserts,
            "deletes": len(envs) - upserts,
            "records": len(envs),
            "qbo_count": _safe_count(client, spec),
            "watermark": watermark,
            "plan": asdict(plan),
        })
        log.info("%s: %d upserts, %d deletes, %d files", spec.name, upserts, len(envs) - upserts, len(files))

    manifest = {
        "run_id": run_id,
        "env": env,
        "realm_id": realm_id,
        "mode": mode,
        "bucket": bucket,
        "server_time": server_time,
        "watermark": watermark,
        "extracted_at": extracted_at,
        "entities": entries,
    }
    sink.put(f"{MANIFEST_PREFIX}/{run_id}.json", json.dumps(manifest, indent=1).encode(), "application/json")
    return manifest
