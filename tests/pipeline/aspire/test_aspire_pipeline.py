import gzip
import json
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from dkc_finance_mart.connectors.config import ConfigError
from dkc_finance_mart.pipeline.aspire import extract, flatten
from dkc_finance_mart.pipeline.aspire.registry import EntitySpec, load_registry, select

# -- registry ------------------------------------------------------------------------


def test_repo_registry_loads_and_is_consistent():
    specs = load_registry()
    assert len(specs) >= 30
    inv = specs["Invoices"]
    assert inv.table == "invoice" and inv.key == ("InvoiceID",) and inv.updated == "LastModifiedDateTime"
    assert inv.children == {"InvoiceOpportunities": "invoice_opportunity"}
    assert specs["Properties"].mode == "full" and specs["Properties"].children == {"PropertyContacts": "property_contact"}
    assert "PropertyContacts" not in specs
    assert "EmployeePin" in specs["Contacts"].drop_fields
    for s in specs.values():
        assert len(s.key) == 1, s.name
        if s.mode == "incremental":
            assert s.updated, s.name


def test_registry_rejects_bad_specs(tmp_path):
    bad = tmp_path / "r.yml"
    bad.write_text("entities:\n  X: {table: x, key: XID, mode: incremental}\n")
    with pytest.raises(ConfigError, match="updated"):
        load_registry(bad)
    bad.write_text("entities:\n  X: {table: x, key: [A, B], mode: full}\n")
    with pytest.raises(ConfigError, match="composite"):
        load_registry(bad)
    bad.write_text("entities:\n  X: {table: x, key: A, mode: full}\n  Y: {table: y, key: B, mode: full, children: {L: x}}\n")
    with pytest.raises(ConfigError, match="used twice"):
        load_registry(bad)


def test_select():
    specs = {"A": EntitySpec("A", "a", ("AID",), "full"), "B": EntitySpec("B", "b", ("BID",), "full", enabled=False)}
    assert [s.name for s in select(specs, None)] == ["A"]
    with pytest.raises(ConfigError):
        select(specs, ["B"])
    with pytest.raises(ConfigError):
        select(specs, ["Nope"])


# -- flatten -------------------------------------------------------------------------


@pytest.mark.parametrize("name,expected", [
    ("InvoiceID", "invoice_id"), ("GEOLocationLatitude", "geo_location_latitude"), ("OTHours", "ot_hours"),
    ("LastModifiedByUserId", "last_modified_by_user_id"), ("Id", "id"), ("PropertyAddressZipCode", "property_address_zip_code"),
])
def test_snake(name, expected):
    assert flatten.snake(name) == expected


def test_infer_types():
    assert flatten.infer_type("Active", [True, None]) == "boolean"
    assert flatten.infer_type("BranchID", [1, 2]) == "bigint"
    # Whole-number amounts must not become bigint: a later 12.5 would not fit.
    assert flatten.infer_type("Amount", [100, 200]) == flatten.NUMBER
    assert flatten.infer_type("Amount", [100, 12.5]) == flatten.NUMBER
    assert flatten.infer_type("InvoiceDate", ["2023-08-25T00:00:00Z"]) == "timestamp"
    assert flatten.infer_type("Notes", ["x", 3]) == "string"
    assert flatten.infer_type("Tags", [[{"a": 1}]]) == "string"
    # All null in the first batch: typed by name.
    assert flatten.infer_type("WorkTicketID", [None]) == "bigint"
    assert flatten.infer_type("CompletedDateTime", []) == "timestamp"
    assert flatten.infer_type("IsTaxable", []) == "boolean"
    assert flatten.infer_type("Memo", []) == "string"


INVOICE = {
    "InvoiceID": 114, "InvoiceNumber": 9001, "Amount": 125.5, "Active": True,
    "InvoiceDate": "2023-08-25T00:00:00Z", "LastModifiedDateTime": "2023-08-28T20:11:38.343Z",
    "LastModifiedByUserID": 7, "LastModifiedByUserId": 8, "Meta": {"a": 1},
    "InvoiceOpportunities": [{"InvoiceOpportunityID": 1, "Amount": 100}, {"InvoiceOpportunityID": 2, "Amount": 25.5}],
}


def env(payload, run="r1"):
    return {"entity": "Invoices", "id": str(payload["InvoiceID"]), "updated_at": payload.get("LastModifiedDateTime"),
            "op": "upsert", "payload": payload, "extracted_at": "2026-12-16T10:00:00+00:00", "run_id": run}


def test_header_columns_new_table():
    cols = flatten.header_columns(["InvoiceID"], ["InvoiceOpportunities"], [INVOICE])
    names = [c.name for c in cols]
    assert names[0] == "invoice_id" and cols[0].type == "bigint"
    assert "invoice_opportunities" not in names                    # child array -> own table
    assert names.count("last_modified_by_user_id") == 1           # first spelling wins
    assert names[-5:] == ["_raw", "_run_id", "_extracted_at", "is_deleted", "deleted_at"]
    types = {c.name: c.type for c in cols}
    assert types["amount"] == flatten.NUMBER and types["invoice_date"] == "timestamp"
    assert types["meta"] == "string" and types["active"] == "boolean"


def test_existing_table_order_and_types_win():
    existing = {"invoice_id": "bigint", "amount": "string", "_raw": "string", "_run_id": "string",
                "_extracted_at": "timestamp", "is_deleted": "boolean", "deleted_at": "timestamp"}
    cols = flatten.header_columns(["InvoiceID"], ["InvoiceOpportunities"], [INVOICE], existing)
    names = [c.name for c in cols]
    # Existing columns keep their positions; new ones go after them, as ALTER TABLE ADD COLUMNS does.
    assert names[:7] == list(existing)
    assert "invoice_number" in names[7:]
    assert {c.name: c.type for c in cols}["amount"] == "string"
    row = flatten.header_row(cols, env(INVOICE))
    assert row[1] == "125.5"


def test_header_row_converts_and_audits():
    cols = flatten.header_columns(["InvoiceID"], ["InvoiceOpportunities"], [INVOICE])
    row = dict(zip([c.name for c in cols], flatten.header_row(cols, env(INVOICE)), strict=True))
    assert row["invoice_id"] == 114
    assert row["amount"] == Decimal("125.500000")
    assert row["invoice_date"] == datetime(2023, 8, 25, tzinfo=timezone.utc)
    assert row["meta"] == '{"a":1}'
    assert row["is_deleted"] is False and row["_run_id"] == "r1"
    assert json.loads(row["_raw"])["InvoiceID"] == 114


def test_unconvertible_values_become_null_and_are_counted():
    cols = flatten.header_columns(["InvoiceID"], [], [INVOICE])
    odd = {**INVOICE, "Amount": "n/a", "InvoiceDate": "soon"}
    stats = flatten.Stats()
    row = dict(zip([c.name for c in cols], flatten.header_row(cols, env(odd), stats), strict=True))
    assert row["amount"] is None and row["invoice_date"] is None
    assert stats.bad == {"amount": 1, "invoice_date": 1}


def test_child_rows():
    items = INVOICE["InvoiceOpportunities"]
    cols = flatten.child_columns(items)
    assert [c.name for c in cols] == ["_parent_id", "invoice_opportunity_id", "amount", "_run_id", "_extracted_at"]
    rows = flatten.child_rows(cols, "InvoiceOpportunities", env(INVOICE), "InvoiceID")
    assert [(r[0], r[1], r[2]) for r in rows] == [(114, 1, Decimal("100.000000")), (114, 2, Decimal("25.500000"))]


def test_convert():
    assert flatten.convert(3.0, "bigint") == 3
    assert flatten.convert("12", "bigint") == 12
    with pytest.raises(flatten.Unconvertible):
        flatten.convert(1.5, "bigint")
    with pytest.raises(flatten.Unconvertible):
        flatten.convert(True, "decimal(18,6)")
    assert flatten.convert(True, "string") == "true"
    assert flatten.convert("2026-12-16T22:02:23.01Z", "timestamp") == datetime(2026, 12, 16, 22, 2, 23, 10000,
                                                                              tzinfo=timezone.utc)


def test_latest_keeps_newest_per_id():
    a = env({**INVOICE, "LastModifiedDateTime": "2026-12-01T00:00:00Z", "Amount": 1})
    b = env({**INVOICE, "LastModifiedDateTime": "2026-12-02T00:00:00Z", "Amount": 2})
    (only,) = flatten.latest([b, a])
    assert only["payload"]["Amount"] == 2


# -- extract -------------------------------------------------------------------------


class FakeAspire:
    """Serves collections from memory with the same paging semantics as the API."""

    def __init__(self, data):
        self.data = data
        self.calls = []

    def iter_keyset(self, path, key, filt=None, select=None, page_size=1000):
        self.calls.append((path, filt, select))
        rows = sorted(self.data[path], key=lambda r: r[key])
        if filt:
            field, _, since = filt.split(" ")
            rows = [r for r in rows if r.get(field) and r[field] >= since]
        for r in rows:
            yield {key: r[key]} if select else r


class MemSink:
    def __init__(self):
        self.objects = {}

    def put(self, key, body, content_type=""):
        self.objects[key] = body


class State:
    def __init__(self, rows):
        self.rows = rows

    def get(self, entity):
        return self.rows.get(entity)


def test_next_watermark_is_previous_midnight_utc():
    now = datetime(2026, 12, 17, 10, 30, tzinfo=timezone.utc)
    assert extract.next_watermark(now) == "2026-12-16T00:00:00Z"


def test_plan_path():
    inc = EntitySpec("Invoices", "invoice", ("InvoiceID",), "incremental", "LastModifiedDateTime")
    full = EntitySpec("Divisions", "division", ("DivisionID",), "full")
    assert extract.plan_path(inc, None, "auto") == ("backfill", None)
    assert extract.plan_path(inc, {"status": "incremental", "watermark": "W"}, "auto") == ("incremental", "W")
    assert extract.plan_path(inc, {"status": "incremental", "watermark": "W"}, "full") == ("backfill", None)
    assert extract.plan_path(full, {"status": "full"}, "auto") == ("full", None)
    with pytest.raises(ValueError):
        extract.plan_path(inc, None, "weird")


def test_run_extract_writes_files_ids_and_manifest():
    inv = EntitySpec("Invoices", "invoice", ("InvoiceID",), "incremental", "LastModifiedDateTime",
                     children={"InvoiceOpportunities": "invoice_opportunity"}, drop_fields=("Secret",))
    pc = EntitySpec("Divisions", "division", ("DivisionID",), "full")
    client = FakeAspire({
        "Invoices": [
            {"InvoiceID": 2, "LastModifiedDateTime": "2026-12-16T09:00:00Z", "Secret": "x"},
            {"InvoiceID": 1, "LastModifiedDateTime": "2026-11-01T00:00:00Z", "Secret": "x"},
        ],
        "Divisions": [{"DivisionID": 6}, {"DivisionID": 5}],
    })
    sink = MemSink()
    state = State({"Invoices": {"status": "incremental", "watermark": "2026-12-15T00:00:00Z"}})
    manifest = extract.run_extract(client=client, specs=[inv, pc], state_store=state, sink=sink, bucket="b",
                                   run_id="run1", env="dev", now=datetime(2026, 12, 16, 12, tzinfo=timezone.utc))
    e_inv, e_pc = manifest["entities"]
    assert e_inv["path"] == "incremental" and e_inv["records"] == 1 and e_inv["live_count"] == 2
    assert e_inv["key_columns"] == ["invoice_id"] and e_inv["children"] == {"InvoiceOpportunities": "invoice_opportunity"}
    assert e_pc["path"] == "full" and e_pc["records"] == 2 and e_pc["ids_file"] is None
    assert manifest["watermark"] == "2026-12-15T00:00:00Z"
    # The key snapshot is taken before the change read.
    assert client.calls[0] == ("Invoices", None, "InvoiceID")
    assert client.calls[1] == ("Invoices", "LastModifiedDateTime ge 2026-12-15T00:00:00Z", None)

    ids = json.loads(gzip.decompress(sink.objects[e_inv["ids_file"]]))
    assert ids == [1, 2]
    (line,) = gzip.decompress(sink.objects[e_inv["files"][0]]).decode().splitlines()
    rec = json.loads(line)
    assert rec["id"] == "2" and "Secret" not in rec["payload"] and rec["updated_at"] == "2026-12-16T09:00:00Z"
    pc_lines = gzip.decompress(sink.objects[e_pc["files"][0]]).decode().splitlines()
    assert [json.loads(x)["id"] for x in pc_lines] == ["5", "6"]
    assert json.loads(sink.objects["bronze/aspire/_manifests/run1.json"])["source"] == "aspire"


def test_inline_images_are_stripped_text_kept():
    rec = {"InvoiceID": 1, "Note": '<p>Scope</p><img src="data:image/png;base64,iVBORw0KGgo+/=AAA">done',
           "Items": [{"Text": "data:image/jpeg;base64,/9j/4AAQ"}]}
    spec = EntitySpec("Invoices", "invoice", ("InvoiceID",), "full")
    out = extract.envelope(spec, rec, run_id="r", extracted_at="t")["payload"]
    assert out["Note"] == '<p>Scope</p><img src="data:image/omitted">done'
    assert out["Items"][0]["Text"] == "data:image/omitted"
