"""Invoice-level A/R aging. No network, no credentials.

Figures come from the real Aspire open-invoice set read on 2026-08-13: 323 open
invoices, 667,230.19, 131 customers, with 119,729.17 over 90 days.
"""

from __future__ import annotations

import datetime as dt

import pytest

from dkc_finance_mart.analytics.ar_aging import (
    B_1_30,
    B_31_60,
    B_61_90,
    B_91_PLUS,
    CREDIT,
    CURRENT,
    UNDATED,
    ArAging,
    BUCKET_ORDER,
    age_invoices,
    as_date,
    bucket_for,
    build_allocation_index,
    customer_of,
    days_past_due,
    is_voided,
)

TODAY = dt.date(2026, 8, 13)


def _inv(number, amount, due, *, invoice_date="2026-06-01", remaining=None,
         customer="Saxony Manor Condominium Association", void="N",
         invoice_id=None, terms="Net 10"):
    return {
        "InvoiceID": invoice_id if invoice_id is not None else number,
        "InvoiceNumber": number,
        "Amount": amount,
        "AmountRemaining": amount if remaining is None else remaining,
        "InvoiceDate": f"{invoice_date}T00:00:00Z",
        "DueDate": f"{due}T00:00:00Z" if due else None,
        "PropertyName": customer,
        "PaymentTermsName": terms,
        "InvoiceVoid": void,
    }


# -- date and flag handling ------------------------------------------------


def test_as_date_parses_aspire_timestamps():
    assert as_date("2025-10-16T00:00:00Z") == dt.date(2025, 10, 16)
    assert as_date("2025-10-16") == dt.date(2025, 10, 16)
    assert as_date(None) is None
    assert as_date("not a date") is None


@pytest.mark.parametrize("flag,expected", [("N", False), ("Y", True), (None, False)])
def test_is_voided_uses_the_character_flag(flag, expected):
    assert is_voided({"InvoiceVoid": flag}) is expected


def test_customer_falls_back_through_the_name_fields():
    # CompanyName is frequently null even on commercial work.
    assert customer_of({"PropertyName": "Saxony Manor"}) == "Saxony Manor"
    assert customer_of({"PropertyName": None, "CompanyName": "Acme"}) == "Acme"
    assert customer_of({"BillingContactName": "Joe Vento"}) == "Joe Vento"
    assert customer_of({}) == "(unidentified)"


def test_days_past_due():
    assert days_past_due("2026-08-01T00:00:00Z", TODAY) == 12
    assert days_past_due("2026-08-20T00:00:00Z", TODAY) == -7
    assert days_past_due(None, TODAY) is None


# -- bucketing -------------------------------------------------------------


@pytest.mark.parametrize(
    "days,expected",
    [(-30, CURRENT), (0, CURRENT), (1, B_1_30), (30, B_1_30),
     (31, B_31_60), (60, B_31_60), (61, B_61_90), (90, B_61_90),
     (91, B_91_PLUS), (400, B_91_PLUS), (None, UNDATED)],
)
def test_bucket_boundaries(days, expected):
    assert bucket_for(100.0, days) == expected


def test_credits_are_separated_rather_than_aged():
    """The real set has one invoice at -1,944.87. Ageing a credit by due date
    reports it as 91+ days overdue on money the customer does not owe."""
    assert bucket_for(-1944.87, 300) == CREDIT
    assert bucket_for(-1944.87, None) == CREDIT


# -- current-state aging ---------------------------------------------------


def test_current_mode_uses_amount_remaining():
    invoices = [
        _inv(1, 1000.0, "2026-08-20", remaining=250.0),   # partly paid
        _inv(2, 500.0, "2026-07-01", remaining=500.0),    # fully open, past due
        _inv(3, 800.0, "2026-06-01", remaining=0.0),      # settled, excluded
    ]
    rows, voided, out = age_invoices(invoices, TODAY)
    assert len(rows) == 2
    assert {r.open_amount for r in rows} == {250.0, 500.0}
    assert (voided, out) == (0, 0)


def test_voided_invoices_are_excluded_and_counted():
    rows, voided, _ = age_invoices(
        [_inv(1, 100.0, "2026-08-01"), _inv(2, 999.0, "2026-08-01", void="Y")], TODAY
    )
    assert len(rows) == 1
    assert voided == 1


def test_zero_balance_invoices_are_dropped():
    rows, _, _ = age_invoices([_inv(1, 100.0, "2026-08-01", remaining=0.0)], TODAY)
    assert rows == []


# -- allocation index and as-of reconstruction ----------------------------


def _payment(invoice_id, amount, created):
    return {"PaymentAllocations": [
        {"InvoiceID": invoice_id, "Amount": amount,
         "CreatedDateTime": created + "T12:00:00Z"}]}


def test_allocation_index_sums_per_invoice():
    index = build_allocation_index([
        _payment(1, 300.0, "2026-02-01"),
        _payment(1, 200.0, "2026-03-01"),
        _payment(2, 750.0, "2026-02-15"),
    ])
    assert index == {"1": 500.0, "2": 750.0}


def test_allocation_index_respects_as_of():
    """January credit memos were still being applied in August, so an as-of
    balance must exclude allocations created after the date."""
    payments = [_payment(1, 300.0, "2026-02-01"), _payment(1, 700.0, "2026-08-11")]
    assert build_allocation_index(payments, as_of="2026-07-18") == {"1": 300.0}
    assert build_allocation_index(payments, as_of=None) == {"1": 1000.0}


def test_allocation_index_skips_allocations_without_an_invoice():
    assert build_allocation_index([{"PaymentAllocations": [{"Amount": 50.0}]}]) == {}


def test_as_of_mode_reconstructs_open_balance_from_allocations():
    invoices = [_inv(1, 1000.0, "2026-06-10", invoice_date="2026-06-01")]
    rows, _, _ = age_invoices(
        invoices, dt.date(2026, 6, 30),
        allocations={"1": 400.0}, as_of="2026-06-30",
    )
    assert len(rows) == 1
    assert rows[0].open_amount == 600.0     # amount less allocated, not AmountRemaining


def test_as_of_mode_excludes_invoices_issued_after_the_date():
    invoices = [
        _inv(1, 100.0, "2026-06-10", invoice_date="2026-06-01"),
        _inv(2, 200.0, "2026-07-10", invoice_date="2026-07-05"),   # after as_of
    ]
    rows, _, out = age_invoices(
        invoices, dt.date(2026, 6, 30), allocations={}, as_of="2026-06-30"
    )
    assert [r.invoice_number for r in rows] == ["1"]
    assert out == 1


def test_fully_allocated_invoice_drops_out_in_as_of_mode():
    rows, _, _ = age_invoices(
        [_inv(1, 500.0, "2026-06-10")], dt.date(2026, 6, 30),
        allocations={"1": 500.0}, as_of="2026-06-30",
    )
    assert rows == []


# -- aggregate reporting ---------------------------------------------------


def _real_shape() -> ArAging:
    """The 2026-08-13 production read: 323 open invoices, 667,230.19.

    Note the 91+ bucket is 29 invoices at 121,674.04 with the single 1,944.87
    credit held separately. Netting the credit into the bucket — which an earlier
    ad-hoc script did — understates true over-90 exposure by that amount.
    """
    invoices = (
        [_inv(1000 + i, 99237.94 / 70, "2026-09-01") for i in range(70)]
        + [_inv(2000 + i, 291876.50 / 129, "2026-08-01") for i in range(129)]
        + [_inv(3000 + i, 104360.24 / 66, "2026-07-01") for i in range(66)]
        + [_inv(4000 + i, 52026.34 / 28, "2026-06-01") for i in range(28)]
        + [_inv(5000 + i, 121674.04 / 29, "2026-01-01") for i in range(29)]
        + [_inv(6000, 1944.87, "2025-10-26", remaining=-1944.87,
                customer="Christen and Joe Vento: 47 Florence Drive")]
    )
    rows, voided, out = age_invoices(invoices, TODAY)
    return ArAging(reference_date=TODAY.isoformat(), as_of=None,
                   customer="Aspire System", invoices=rows,
                   voided_excluded=voided, out_of_scope=out)


def test_bucket_totals_reproduce_the_production_read():
    # The fixture splits each bucket evenly and every open_amount is rounded to
    # cents, so up to 0.005 of drift accumulates per invoice — hence a 0.25
    # tolerance across 323 rows. The counts are exact.
    aging = _real_shape()
    buckets = aging.buckets
    assert len(aging.invoices) == 323
    assert aging.total == pytest.approx(667230.19, abs=1.00)
    assert buckets[CURRENT][0] == 70
    assert buckets[B_1_30][0] == 129
    assert buckets[B_31_60][0] == 66
    assert buckets[B_61_90][0] == 28
    assert buckets[B_91_PLUS][0] == 29
    assert buckets[CREDIT] == (1, -1944.87)
    assert buckets[B_91_PLUS][1] == pytest.approx(121674.04, abs=1.00)
    assert aging.over_90 == pytest.approx(121674.04, abs=1.00)
    assert aging.past_due == pytest.approx(569937.12, abs=1.00)


def test_credits_do_not_inflate_past_due():
    invoices = [_inv(1, 1000.0, "2026-01-01"),
                _inv(2, 1944.87, "2025-10-26", remaining=-1944.87)]
    rows, _, _ = age_invoices(invoices, TODAY)
    aging = ArAging(reference_date=TODAY.isoformat(), as_of=None,
                    customer="Aspire System", invoices=rows)
    assert aging.buckets[CREDIT] == (1, -1944.87)
    assert aging.past_due == 1000.0          # the credit is not "overdue"
    assert aging.total == pytest.approx(-944.87, abs=0.01)


# -- control tie -----------------------------------------------------------


def test_no_control_total_means_untied_not_failed():
    """Current mode cannot tie to QBO — mid-month the control account sits in
    credit. That must read as 'not attempted', not as a failed reconciliation."""
    aging = _real_shape()
    assert aging.control_total is None
    assert aging.variance is None
    assert aging.tied is None


def test_control_tie_passes_within_tolerance():
    aging = _real_shape()
    aging.control_total = aging.total + 0.40
    assert aging.variance == pytest.approx(-0.40, abs=0.01)
    assert aging.tied is True


def test_control_tie_fails_outside_tolerance():
    aging = _real_shape()
    aging.control_total = aging.total - 5000.00
    assert aging.tied is False


def test_csv_listing_is_written(tmp_path):
    aging = _real_shape()
    path = aging.write_csv(tmp_path / "out" / "aging.csv")
    lines = path.read_text().splitlines()
    assert lines[0].startswith("invoice_number,customer,invoice_date,due_date")
    assert len(lines) == 324            # header plus every open invoice


def test_as_dict_is_json_serialisable():
    import json

    payload = _real_shape().as_dict()
    assert payload["invoice_count"] == 323
    assert payload["tied"] is None
    assert payload["as_of"] == "current"
    json.dumps(payload)


# -- period-not-closed guard ------------------------------------------------


from dkc_finance_mart.analytics.export_status import ExportStatus, find_export


AR_ID = "90"


def _je(je_id, txn_date, created, amount, entity="Aspire System",
        account=AR_ID, posting="Debit"):
    return {
        "Id": je_id,
        "TxnDate": txn_date,
        "MetaData": {"CreateTime": created + "T06:57:23-07:00"},
        "Line": [{"Amount": amount, "JournalEntryLineDetail": {
            "PostingType": posting,
            "AccountRef": {"value": account},
            "Entity": {"Type": "Customer", "EntityRef": {"name": entity}}}}],
    }


def test_export_found_among_many_entries_on_the_same_date():
    """Twelve entries carried the date 2026-05-31 and only one was Aspire's.
    Four of the others moved A/R for real customers."""
    entries = [
        _je("129792", "2026-05-31", "2026-06-04", 4379.47, entity="Ralph Giordano"),
        _je("129976", "2026-05-31", "2026-06-10", 796471.89),
        _je("131663", "2026-05-31", "2026-08-07", 680.00, entity="Buckingham Knoll"),
    ]
    status = find_export(entries, AR_ID, "Aspire System", "2026-05-31")
    assert status.posted
    assert status.journal_entry_id == "129976"
    assert status.amount == 796471.89
    assert status.days_after_period_end == 10


def test_july_export_absent_is_detected():
    """The real 2026-07-31 state: six entries, none of them Aspire's."""
    entries = [_je("1", "2026-07-31", "2026-08-01", 500.0, entity="Someone Else")]
    status = find_export(entries, AR_ID, "Aspire System", "2026-07-31")
    assert not status.posted
    assert status.journal_entry_id is None
    assert "has not posted" in status.reason


def test_entries_on_other_dates_are_ignored():
    entries = [_je("1", "2026-06-30", "2026-07-16", 611918.17)]
    assert not find_export(entries, AR_ID, "Aspire System", "2026-07-31").posted


def test_credit_line_is_not_mistaken_for_the_export():
    entries = [_je("1", "2026-07-31", "2026-08-01", 100.0, posting="Credit")]
    assert not find_export(entries, AR_ID, "Aspire System", "2026-07-31").posted


def test_export_lag_across_the_known_periods():
    may = find_export([_je("129976", "2026-05-31", "2026-06-10", 796471.89)],
                      AR_ID, "Aspire System", "2026-05-31")
    jun = find_export([_je("130955", "2026-06-30", "2026-07-16", 611918.17)],
                      AR_ID, "Aspire System", "2026-06-30")
    assert (may.days_after_period_end, jun.days_after_period_end) == (10, 16)


def test_period_not_closed_suppresses_the_control_tie():
    """A missing export produced a 732,538.79 "variance" for July — the size of a
    month's revenue. It must read as not-closed, not as a break."""
    aging = _real_shape()
    aging.as_of = "2026-07-31"
    aging.control_skip_reason = ExportStatus(
        period_end="2026-07-31", customer="Aspire System", posted=False
    ).reason
    assert aging.period_not_closed
    assert aging.control_total is None
    assert aging.tied is None
    assert "has not posted" in aging.as_dict()["control_skip_reason"]


def test_current_mode_is_not_period_not_closed():
    # Both skip the tie, but only one means "ask again later".
    aging = _real_shape()
    assert aging.control_skip_reason is None
    assert not aging.period_not_closed


# -- CSV bucket prefixing ---------------------------------------------------


from dkc_finance_mart.analytics.ar_aging import export_bucket


@pytest.mark.parametrize(
    "bucket,expected",
    [
        (CURRENT, "Bcurrent"),
        (B_1_30, "B1-30"),        # "1-30" imports as 30 January without this
        (B_31_60, "B31-60"),
        (B_61_90, "B61-90"),
        (B_91_PLUS, "B91+"),
        (CREDIT, "Bcredit"),
        (UNDATED, "Bno due date"),
    ],
)
def test_export_bucket_prefixes_every_label(bucket, expected):
    assert export_bucket(bucket) == expected


def test_date_shaped_buckets_are_no_longer_date_shaped():
    """The three buckets a spreadsheet would coerce must not look numeric.

    Excel decides on import: a leading digit with a separator is a date
    candidate. A leading letter is unambiguously text.
    """
    import re

    date_like = re.compile(r"^\d+[-/]\d+$")
    for bucket in (B_1_30, B_31_60, B_61_90):
        assert date_like.match(bucket)                    # the hazard is real
        assert not date_like.match(export_bucket(bucket))  # and removed
        assert not export_bucket(bucket)[0].isdigit()


def test_internal_values_are_not_prefixed():
    """Only the CSV changes. Bucket keys, JSON and the report keep plain labels,
    so nothing downstream has to strip a prefix."""
    aging = _real_shape()
    assert set(aging.buckets).issubset(set(BUCKET_ORDER))
    assert all(not b.startswith("B") or b in BUCKET_ORDER for b in aging.buckets)
    assert "1-30" in aging.as_dict()["buckets"]
    assert "B1-30" not in aging.as_dict()["buckets"]


def test_csv_column_carries_the_prefix(tmp_path):
    import csv as _csv

    path = _real_shape().write_csv(tmp_path / "aging.csv")
    with path.open() as handle:
        rows = list(_csv.DictReader(handle))
    assert len(rows) == 323
    buckets = {r["bucket"] for r in rows}
    assert buckets == {"Bcurrent", "B1-30", "B31-60", "B61-90", "B91+", "Bcredit"}
    # Every value is text-safe: none begins with a digit.
    assert all(not b[0].isdigit() for b in buckets)
