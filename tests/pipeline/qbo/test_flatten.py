from datetime import date, datetime, timezone
from decimal import Decimal

import pytest

from dkc_finance_mart.pipeline.qbo import flatten

ENV = {"realm_id": "123", "run_id": "run-1", "extracted_at": "2026-12-15T13:00:00+00:00",
       "updated_at": "2026-12-15T05:00:00-08:00"}

BILL = {
    "Id": "135469", "SyncToken": "1", "DocNumber": "INV-9", "TxnDate": "2026-11-30",
    "TotalAmt": 1234.5, "CurrencyRef": {"value": "USD"}, "DueDate": "2026-12-30", "Balance": 1234.5,
    "VendorRef": {"value": "77", "name": "Tree-Ex"}, "APAccountRef": {"value": "33", "name": "Accounts Payable"},
    "MetaData": {"CreateTime": "2026-11-30T09:00:00-08:00", "LastUpdatedTime": "2026-12-01T10:30:00-08:00"},
    "Line": [
        {"Id": "1", "LineNum": 1, "Description": "Mulch", "Amount": 1000.0,
         "DetailType": "AccountBasedExpenseLineDetail",
         "AccountBasedExpenseLineDetail": {"AccountRef": {"value": "90", "name": "Inventory Holding-Material"},
                                           "BillableStatus": "NotBillable", "TaxCodeRef": {"value": "NON"}}},
        {"Id": "2", "LineNum": 2, "Amount": 234.5, "DetailType": "AccountBasedExpenseLineDetail",
         "AccountBasedExpenseLineDetail": {"AccountRef": {"value": "91"},
                                           "CustomerRef": {"value": "5", "name": "Aspire System"}}},
    ],
}


def row_dict(entity, record):
    cols = [c for c, _ in flatten.header_columns(entity)]
    return dict(zip(cols, flatten.header_row(entity, record, ENV), strict=True))


def line_dicts(entity, record):
    cols = [c for c, _ in flatten.LINE_COLUMNS]
    return [dict(zip(cols, r, strict=True)) for r in flatten.line_rows(entity, record, ENV)]


def test_bill_header_types_and_refs():
    r = row_dict("Bill", BILL)
    assert r["id"] == "135469"
    assert r["txn_date"] == date(2026, 11, 30)
    assert r["total_amt"] == Decimal("1234.50")
    assert r["vendor_id"] == "77" and r["vendor_name"] == "Tree-Ex"
    assert r["ap_account_name"] == "Accounts Payable"
    assert r["updated_at"] == datetime(2026, 12, 1, 18, 30, tzinfo=timezone.utc)
    assert r["is_deleted"] is False and r["deleted_at"] is None
    assert r["realm_id"] == "123" and r["sync_token"] == "1" and r["_run_id"] == "run-1"
    assert '"Id":"135469"' in r["_raw"]


def test_row_length_matches_columns_for_every_entity():
    for entity in flatten.HEADERS:
        assert len(flatten.header_row(entity, {"Id": "1"}, ENV)) == len(flatten.header_columns(entity))


def test_bill_lines():
    lines = line_dicts("Bill", BILL)
    assert [line["line_key"] for line in lines] == ["1", "2"]
    assert lines[0]["account_name"] == "Inventory Holding-Material"
    assert lines[0]["amount"] == Decimal("1000.00")
    assert lines[0]["billable_status"] == "NotBillable" and lines[0]["tax_code_id"] == "NON"
    assert lines[1]["entity_name"] == "Aspire System" and lines[1]["entity_type"] == "Customer"
    assert all(line["txn_date"] == date(2026, 11, 30) for line in lines)
    assert len(flatten.line_rows("Bill", BILL, ENV)[0]) == len(flatten.LINE_COLUMNS)


def test_journal_entry_posting_type_and_entity():
    je = {"Id": "9", "TxnDate": "2026-10-31", "Line": [
        {"Id": "0", "Amount": 100, "DetailType": "JournalEntryLineDetail",
         "JournalEntryLineDetail": {"PostingType": "Debit", "AccountRef": {"value": "184", "name": "Over/Under Aspire"},
                                    "Entity": {"Type": "Customer", "EntityRef": {"value": "5", "name": "Aspire System"}}}},
        {"Id": "1", "Amount": 100, "DetailType": "JournalEntryLineDetail",
         "JournalEntryLineDetail": {"PostingType": "Credit", "AccountRef": {"value": "1"}}},
    ]}
    lines = line_dicts("JournalEntry", je)
    assert [line["posting_type"] for line in lines] == ["Debit", "Credit"]
    assert lines[0]["entity_type"] == "Customer" and lines[0]["entity_id"] == "5"


def test_payment_lines_without_id_get_ordinal_keys_and_linked_txn():
    pay = {"Id": "50", "TxnDate": "2026-11-01", "TotalAmt": 30,
           "Line": [{"Amount": 10, "LinkedTxn": [{"TxnId": "7", "TxnType": "Invoice"}]},
                    {"Amount": 20, "LinkedTxn": [{"TxnId": "8", "TxnType": "Invoice"}]}]}
    lines = line_dicts("Payment", pay)
    assert [line["line_key"] for line in lines] == ["#0", "#1"]
    assert lines[1]["linked_txn"] == [("8", "Invoice", None)]


def test_subtotal_lines_dropped_and_deposit_check_num_kept():
    inv = {"Id": "1", "Line": [{"Id": "1", "Amount": 5, "DetailType": "SalesItemLineDetail",
                                "SalesItemLineDetail": {"ItemRef": {"value": "3", "name": "Mow"}, "Qty": 2,
                                                        "UnitPrice": 2.5}},
                               {"Amount": 5, "DetailType": "SubTotalLineDetail", "SubTotalLineDetail": {}}]}
    lines = line_dicts("Invoice", inv)
    assert len(lines) == 1 and lines[0]["item_name"] == "Mow" and lines[0]["qty"] == Decimal("2.000000")
    dep = {"Id": "2", "Line": [{"Id": "1", "Amount": 9, "DetailType": "DepositLineDetail",
                                "DepositLineDetail": {"AccountRef": {"value": "4"}, "CheckNum": "BD-4411"}}]}
    assert line_dicts("Deposit", dep)[0]["check_num"] == "BD-4411"


def test_invoice_custom_fields():
    inv = {"Id": "1", "CustomField": [{"DefinitionId": "1", "Name": "P.O. Number", "Type": "StringType",
                                       "StringValue": "PO-77"}]}
    r = row_dict("Invoice", inv)
    assert r["po_number"] == "PO-77" and r["sales_rep"] is None


def test_special_identities():
    rate = {"SourceCurrencyCode": "CAD", "TargetCurrencyCode": "USD", "AsOfDate": "2026-12-01", "Rate": 0.73}
    assert flatten.record_id("ExchangeRate", rate) == "CAD|USD|2026-12-01"
    rec = {"JournalEntry": {"Id": "44", "RecurringInfo": {"Name": "Rent", "Active": True}}}
    assert flatten.record_id("RecurringTransaction", rec) == "44"
    r = row_dict("RecurringTransaction", rec)
    assert r["template_type"] == "JournalEntry" and r["name"] == "Rent"
    with pytest.raises(ValueError):
        flatten.record_id("Bill", {"DocNumber": "x"})


def test_scrub_drops_fields():
    assert flatten.scrub({"Id": "1", "SSN": "XXX-XX-1234"}, ("SSN",)) == {"Id": "1"}


def test_deleted_header_row():
    cols = [c for c, _ in flatten.header_columns("Bill")]
    r = dict(zip(cols, flatten.header_row("Bill", {"Id": "1"}, ENV, deleted=True), strict=True))
    assert r["is_deleted"] is True and r["deleted_at"] == datetime(2026, 12, 15, 13, 0, tzinfo=timezone.utc)


def test_envelope_order_prefers_newest_then_delete():
    a = {"updated_at": "2026-12-15T05:00:00-08:00", "sync_token": "2", "op": "upsert"}
    b = {"updated_at": "2026-12-15T14:00:00+01:00", "sync_token": "1", "op": "upsert"}  # earlier instant
    assert flatten.envelope_order_key(a) > flatten.envelope_order_key(b)
    c = dict(a, op="delete")
    assert flatten.envelope_order_key(c) > flatten.envelope_order_key(a)


def test_ddl_quotes_columns():
    assert flatten.ddl([("class", "string"), ("amount", "decimal(18,2)")]) == "`class` string, `amount` decimal(18,2)"
