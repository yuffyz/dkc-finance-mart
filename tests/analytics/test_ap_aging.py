"""A/P aging, payment priority and reporting. No network, no credentials.

Figures are the real 2026-08-14 QuickBooks position: 207 open bills, 120,170.53
across 40 vendors, with Contingent Liabilities holding 189,226.74 and no bills.
"""

from __future__ import annotations

import datetime as dt

import pytest

from dkc_finance_mart.analytics.ap_aging import (
    B_1_30, B_31_60, B_61_90, B_91_PLUS, CRITICAL, CURRENT_TIER, HIGH,
    NOT_DUE, UNDATED, WATCH, ApAging, age_tier, bucket_for, days_overdue,
    exposure_tier, parse_bills, roll_up, severity_for,
)
from dkc_finance_mart.analytics.ap_aging_report import render, write_xlsx

TODAY = dt.date(2026, 8, 14)


def _bill(vendor, amount, due, *, bill_id="1", doc="D1", note=None, txn="2026-07-01"):
    return {
        "Id": bill_id, "DocNumber": doc, "TxnDate": f"{txn}T00:00:00Z",
        "DueDate": f"{due}T00:00:00Z", "TotalAmt": amount, "Balance": amount,
        "VendorRef": {"value": "9", "name": vendor},
        "APAccountRef": {"value": "92", "name": "Accounts Payable"},
        "PrivateNote": note,
    }


def _aging(bills, **kw):
    parsed = parse_bills(bills, TODAY)
    return ApAging(reference_date=TODAY.isoformat(), bills=parsed,
                   vendors=roll_up(parsed), **kw)


# -- bucketing -------------------------------------------------------------


@pytest.mark.parametrize("days,bucket", [
    (-16, NOT_DUE), (0, NOT_DUE), (1, B_1_30), (30, B_1_30),
    (31, B_31_60), (60, B_31_60), (61, B_61_90), (90, B_61_90),
    (91, B_91_PLUS), (286, B_91_PLUS), (None, UNDATED),
])
def test_bucket_boundaries(days, bucket):
    assert bucket_for(days) == bucket


def test_days_overdue_is_positive_when_late():
    assert days_overdue("2026-08-01T00:00:00Z", TODAY) == 13
    assert days_overdue("2026-08-30T00:00:00Z", TODAY) == -16
    assert days_overdue(None, TODAY) is None


# -- severity: the cost of NOT paying -------------------------------------


@pytest.mark.parametrize("amount,tier", [
    (29_256, "A1"), (10_000, "A1"), (9_999, "A2"),
    (2_500, "A2"), (2_499, "A3"), (500, "A3"), (499, "A4"),
])
def test_exposure_tiers_are_scaled_for_ap(amount, tier):
    # A/P runs an order of magnitude smaller than A/R here — the largest vendor
    # is ~29k, so the thresholds are not the A/R ones.
    assert exposure_tier(amount) == tier


@pytest.mark.parametrize("days,tier", [(226, "D1"), (60, "D1"), (59, "D2"),
                                       (30, "D2"), (29, "D3"), (0, "D3")])
def test_age_tiers(days, tier):
    assert age_tier(days) == tier


def test_large_and_long_overdue_is_critical():
    assert severity_for(29_256, 75) == CRITICAL


def test_large_but_only_recently_late_is_high():
    assert severity_for(29_256, 22) == HIGH


def test_small_but_very_old_is_high():
    assert severity_for(575, 286) == HIGH


def test_nothing_overdue_is_current():
    assert severity_for(0, 0) == CURRENT_TIER


def test_small_and_recent_is_watch():
    assert severity_for(200, 5) == WATCH


# -- vendor rollup ---------------------------------------------------------


def test_not_due_is_excluded_from_overdue_and_weighted_age():
    aging = _aging([
        _bill("V", 5_000, "2026-08-30", bill_id="1"),   # not due
        _bill("V", 1_000, "2026-07-01", bill_id="2"),   # 44 days over
    ])
    vendor = aging.vendors[0]
    assert vendor.total == 6_000
    assert vendor.overdue == 1_000
    assert vendor.weighted_days == pytest.approx(44.0, abs=0.5)


def test_due_soon_captures_the_next_seven_days_only():
    aging = _aging([
        _bill("V", 100, "2026-08-18", bill_id="1"),   # 4 days out
        _bill("V", 900, "2026-09-30", bill_id="2"),   # far out
    ])
    assert aging.due_soon == 100
    assert aging.vendors[0].due_soon == 100


def test_aspire_tagged_bills_are_identified():
    aging = _aging([
        _bill("V", 538, "2026-08-13", bill_id="1",
              note="Aspire Receipt Number: 2661"),
        _bill("V", 100, "2026-08-13", bill_id="2", note=None),
    ])
    assert aging.vendors[0].aspire_bills == 1
    tagged = next(b for b in aging.bills if b.from_aspire)
    assert tagged.receipt_number == "2661"


def test_zero_balance_bills_are_dropped():
    bill = _bill("V", 500, "2026-07-01")
    bill["Balance"] = 0
    assert parse_bills([bill], TODAY) == []


# -- suggestions are shape-driven -----------------------------------------


def test_many_tiny_bills_recommends_consolidation():
    """SPARKS has 34 bills totalling 4,027.57 — processing cost is a real share
    of the balance."""
    bills = [_bill("SPARKS", 118.0, "2026-06-01", bill_id=str(i))
             for i in range(34)]
    text = " ".join(_aging(bills).vendors[0].suggestions)
    assert "consolidate" in text.lower()
    assert "monthly statement" in text


def test_very_aged_bill_says_verify_before_paying():
    text = " ".join(_aging([_bill("Elite Fire", 575, "2025-11-01")])
                    .vendors[0].suggestions)
    assert "90 days" in text
    assert "duplicate" in text


def test_critical_vendor_warns_about_supply_hold():
    bills = [_bill("Genesis", 15_000, "2026-06-01", bill_id="1"),
             _bill("Genesis", 15_000, "2026-06-05", bill_id="2")]
    vendor = _aging(bills).vendors[0]
    assert vendor.severity == CRITICAL
    assert any("jobs stop" in s for s in vendor.suggestions)


def test_due_soon_feeds_the_cash_flow_forecast():
    text = " ".join(_aging([_bill("V", 9_557.77, "2026-08-18")])
                    .vendors[0].suggestions)
    assert "Bills to Pay" in text


def test_all_aspire_bills_notes_costs_already_captured():
    bills = [_bill("V", 500, "2026-07-01", bill_id=str(i),
                   note=f"Aspire Receipt Number: {i}") for i in range(3)]
    text = " ".join(_aging(bills).vendors[0].suggestions)
    assert "already captured" in text


def test_current_vendor_states_its_status_first():
    """A current vendor that also trips the concentration rule must still say it
    is current — that status line used to be gated behind "no other notes"."""
    vendor = _aging([_bill("V", 500, "2026-09-30")]).vendors[0]
    assert vendor.severity == CURRENT_TIER
    assert vendor.suggestions[0] == "Nothing overdue. Pay to terms."
    assert any("of open A/P" in s for s in vendor.suggestions)   # concentration too


def test_every_vendor_gets_a_suggestion():
    aging = _aging([_bill("A", 600, "2026-08-10", bill_id="1"),
                    _bill("B", 50, "2026-08-13", bill_id="2")])
    assert all(v.suggestions for v in aging.vendors)


# -- GL reconciliation -----------------------------------------------------


def test_variance_against_the_ap_control_account():
    aging = _aging([_bill("V", 120_170.53, "2026-07-01")],
                   gl_ap_account=119_715.50)
    assert aging.variance == pytest.approx(455.03, abs=0.01)
    assert aging.tied is False


def test_no_control_balance_means_untied_not_failed():
    aging = _aging([_bill("V", 500, "2026-07-01")])
    assert aging.gl_ap_account is None
    assert aging.variance is None
    assert aging.tied is None


def test_parked_subaccount_is_reported_not_folded_in():
    """Contingent Liabilities holds 189,226.74 and no bills. Folding it in would
    make the aging unfootable; omitting it silently would make A/P on the balance
    sheet look wrong."""
    aging = _aging([_bill("V", 500, "2026-07-01")],
                   gl_ap_account=500.0,
                   gl_excluded={"Contingent Liabilities": 189_226.74})
    assert aging.tied is True
    assert aging.gl_excluded["Contingent Liabilities"] == 189_226.74
    assert "Contingent Liabilities" in render(aging)
    assert "holds no bills" in render(aging)


# -- ranking and totals ----------------------------------------------------


def test_ranking_puts_critical_first():
    bills = [_bill("Small", 100, "2026-08-13", bill_id="1"),
             _bill("Big", 30_000, "2026-06-01", bill_id="2")]
    assert [v.vendor for v in _aging(bills).vendors] == ["Big", "Small"]


def test_bucket_totals_foot_to_the_grand_total():
    bills = [_bill("A", 51_303.38, "2026-08-30", bill_id="1"),
             _bill("B", 38_108.88, "2026-08-01", bill_id="2"),
             _bill("C", 4_635.34, "2025-01-01", bill_id="3")]
    aging = _aging(bills)
    assert sum(a for _, a in aging.buckets.values()) == pytest.approx(
        aging.total, abs=0.01)


# -- output ----------------------------------------------------------------


def test_html_is_theme_safe_and_escapes_vendor_names():
    import re

    aging = _aging([_bill("Bob & Sons <Ltd>", 30_000, "2026-06-01")])
    page = render(aging)
    assert "Bob &amp; Sons &lt;Ltd&gt;" in page
    assert "background:var(--ground)" in page
    root = re.search(r":root\s*\{(.*?)\}", page, re.S).group(1)
    defined = set(re.findall(r"(--[a-z0-9-]+)\s*:", root))
    assert not set(re.findall(r"var\((--[a-z0-9-]+)\)", page)) - defined


def test_workbook_has_both_sheets_and_a_detail_row_per_bill(tmp_path):
    from openpyxl import load_workbook

    bills = [_bill(f"V{i}", 100 * (i + 1), "2026-07-01", bill_id=str(i))
             for i in range(5)]
    book = load_workbook(write_xlsx(_aging(bills), tmp_path / "ap.xlsx"))
    assert book.sheetnames == ["Aging", "Detail"]
    assert book["Detail"].max_row == 6          # header + 5 bills
    assert book["Aging"]["A5"].value == "Vendor"


def test_detail_bucket_column_is_prefixed(tmp_path):
    """Same reason as the A/R export: a spreadsheet turns "1-30" into 30 January."""
    from openpyxl import load_workbook

    book = load_workbook(
        write_xlsx(_aging([_bill("V", 500, "2026-08-01")]), tmp_path / "ap.xlsx"))
    detail = book["Detail"]
    bucket_col = [c.value for c in detail[1]].index("Bucket") + 1
    value = detail.cell(row=2, column=bucket_col).value
    assert value == "B1-30"
    assert not value[0].isdigit()
