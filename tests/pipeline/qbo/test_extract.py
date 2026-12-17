import gzip
import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from dkc_finance_mart.pipeline.qbo.extract import (
    build_backfill_page_query,
    build_id_query,
    build_query,
    cdc_deleted,
    iter_backfill,
    run_extract,
)
from dkc_finance_mart.pipeline.qbo.registry import EntitySpec
from dkc_finance_mart.pipeline.qbo.runmode import Plan

BILL = EntitySpec(name="Bill", table="bill", lines=True, cdc_deletes=True)
CUSTOMER = EntitySpec(name="Customer", table="customer", cdc_deletes=True, include_inactive=True)
EMPLOYEE = EntitySpec(name="Employee", table="employee", drop_fields=("SSN",))


def test_queries_per_path():
    assert build_query(BILL, Plan("Bill", "backfill", None, None, False)) == "SELECT * FROM Bill ORDERBY Id"
    assert build_query(BILL, Plan("Bill", "incremental", "2026-12-14T04:45:00-08:00", None, False)) == (
        "SELECT * FROM Bill WHERE MetaData.LastUpdatedTime >= '2026-12-14T04:45:00-08:00' "
        "ORDERBY MetaData.LastUpdatedTime"
    )
    assert build_query(CUSTOMER, Plan("Customer", "incremental", "X", None, False)) == (
        "SELECT * FROM Customer WHERE Active IN (true, false) AND MetaData.LastUpdatedTime >= 'X' "
        "ORDERBY MetaData.LastUpdatedTime"
    )
    assert build_query(CUSTOMER, Plan("Customer", "backfill", None, None, False)) == (
        "SELECT * FROM Customer WHERE Active IN (true, false) ORDERBY Id"
    )
    assert build_id_query(CUSTOMER) == "SELECT Id FROM Customer WHERE Active IN (true, false)"


def test_cdc_deleted_filters_status():
    body = {"CDCResponse": [{"QueryResponse": [
        {"Bill": [{"Id": "1", "status": "Deleted", "MetaData": {"LastUpdatedTime": "2026-12-15T01:00:00-08:00"}},
                  {"Id": "2", "SyncToken": "3"}]}]}]}
    assert [r["Id"] for r in cdc_deleted(body, "Bill")] == ["1"]
    assert cdc_deleted(body, "Invoice") == []


class FakeClient:
    def __init__(self):
        self.settings = SimpleNamespace(realm_id="123")
        self.last_server_time = None
        self.queries = []
        self.cdc_calls = []

    def _get(self, path, params=None):
        return {"CompanyInfo": {}, "time": "2026-12-15T05:00:10.123-08:00"}

    def query(self, statement):
        self.queries.append(statement)
        if statement.startswith("SELECT * FROM Bill"):
            return [{"Id": "1", "SyncToken": "0", "MetaData": {"LastUpdatedTime": "2026-12-15T04:00:00-08:00"}}]
        if statement.startswith("SELECT * FROM Employee"):
            return [{"Id": "e1", "SSN": "XXX-XX-1111", "DisplayName": "A"}]
        return []

    def query_page(self, statement, max_results=1000):
        # backfill pages: first page returns rows, the keyset page after it is empty
        return [] if "Id >" in statement else self.query(statement)

    def cdc(self, entities, since):
        self.cdc_calls.append((entities, since))
        return {"CDCResponse": [{"QueryResponse": [{"Bill": [{"Id": "9", "status": "Deleted"}]}]}]}

    def count(self, entity, where=""):
        return 42


class MemSink:
    def __init__(self):
        self.objects = {}

    def put(self, key, body, content_type=""):
        self.objects[key] = body


class MemState:
    def __init__(self, states):
        self.states = states

    def get(self, entity):
        return self.states.get(entity)


def test_run_extract_backfill_then_incremental_manifest():
    client, sink = FakeClient(), MemSink()
    state = MemState({"Bill": {"status": "incremental", "watermark": "2026-12-14T04:45:00-08:00",
                               "cdc_watermark": "2026-12-14T04:45:00-08:00"}})
    manifest = run_extract(client=client, specs=[BILL, EMPLOYEE], state_store=state, sink=sink,
                           bucket="lake", run_id="r1", env="dev",
                           now=datetime(2026, 12, 15, 13, 0, tzinfo=timezone.utc))

    assert manifest["watermark"] == "2026-12-15T04:45:10-08:00"
    bill, emp = manifest["entities"]
    assert bill["path"] == "incremental" and bill["upserts"] == 1 and bill["deletes"] == 1
    assert emp["path"] == "backfill" and emp["qbo_count"] == 42
    assert client.cdc_calls == [(["Bill"], "2026-12-14T04:45:00-08:00")]
    assert "bronze/qbo/_manifests/r1.json" in sink.objects

    key = bill["files"][0]
    assert key == "bronze/qbo/Bill/dt=2026-12-15/run=r1/part-00000.jsonl.gz"
    rows = [json.loads(x) for x in gzip.decompress(sink.objects[key]).decode().splitlines()]
    assert [(r["id"], r["op"]) for r in rows] == [("1", "upsert"), ("9", "delete")]

    emp_rows = [json.loads(x) for x in gzip.decompress(sink.objects[emp["files"][0]]).decode().splitlines()]
    assert "SSN" not in emp_rows[0]["payload"]


def test_run_extract_id_sweep_writes_ids_file():
    client, sink = FakeClient(), MemSink()
    client.query = lambda s: [{"Id": "2"}, {"Id": "1"}] if s.startswith("SELECT Id") else []
    state = MemState({"Bill": {"status": "incremental", "watermark": "2026-12-14T04:45:00-08:00"}})
    manifest = run_extract(client=client, specs=[BILL], state_store=state, sink=sink, bucket="lake",
                           run_id="r2", env="dev", id_sweep=True,
                           now=datetime(2026, 12, 15, 13, 0, tzinfo=timezone.utc))
    ids_key = manifest["entities"][0]["ids_file"]
    assert json.loads(gzip.decompress(sink.objects[ids_key])) == ["1", "2"]


def test_backfill_page_query_keyset():
    assert build_backfill_page_query(BILL, None) == "SELECT * FROM Bill ORDERBY Id"
    assert build_backfill_page_query(CUSTOMER, "42") == (
        "SELECT * FROM Customer WHERE Active IN (true, false) AND Id > '42' ORDERBY Id")


class PagedClient:
    def __init__(self, ids):
        self.ids = ids
        self.statements = []

    def query_page(self, statement, max_results=1000):
        self.statements.append(statement)
        after = int(statement.split("Id > '")[1].split("'")[0]) if "Id >" in statement else -1
        return [{"Id": str(i)} for i in self.ids if i > after][:max_results]


def test_iter_backfill_walks_pages_by_id():
    client = PagedClient(list(range(1, 8)))
    got = [r["Id"] for r in iter_backfill(client, BILL, page_size=3)]
    assert got == [str(i) for i in range(1, 8)]
    assert client.statements[1].endswith("WHERE Id > '3' ORDERBY Id")


def test_iter_backfill_refuses_runaway():
    client = PagedClient(list(range(1, 100)))
    with pytest.raises(RuntimeError):
        list(iter_backfill(client, BILL, page_size=3, max_rows=6))


def test_iter_backfill_halves_page_size_on_transient_errors():
    from dkc_finance_mart.connectors.qbo.client import QBOTransientError

    class Flaky(PagedClient):
        def query_page(self, statement, max_results=1000):
            if max_results > 250:
                self.statements.append(f"FAIL {max_results}")
                raise QBOTransientError("read timeout")
            return super().query_page(statement, max_results)

    client = Flaky(list(range(1, 601)))
    got = [r["Id"] for r in iter_backfill(client, BILL, page_size=1000)]
    assert len(got) == 600 and got[-1] == "600"
    assert client.statements[:2] == ["FAIL 1000", "FAIL 500"]
