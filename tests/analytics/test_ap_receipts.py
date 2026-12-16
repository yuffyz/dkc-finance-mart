"""A/P receipt matching. No network, no credentials.

Fixtures are the real May 2026 exceptions found against production on
2026-08-13, so a regression here means the extract stopped catching breaks it
demonstrably used to catch.
"""

from __future__ import annotations

import pytest

from dkc_finance_mart.analytics.ap_receipts import (
    AMBIGUOUS,
    AMOUNT_VARIANCE,
    MATCHED,
    MISSING_IN_QBO,
    NOT_SYNCED,
    ORPHAN_IN_QBO,
    ROUNDING,
    extract_receipt_number,
    index_bills_by_receipt,
    match,
    qbo_window,
    resolve_receipt,
)


# -- tag extraction --------------------------------------------------------


@pytest.mark.parametrize(
    "note,expected",
    [
        ("Aspire Receipt Number: 2615", "2615"),
        ("aspire receipt number:2615", "2615"),          # case + no space
        ("Aspire Receipt Number:  2615  ", "2615"),
        ("prefix text\nAspire Receipt Number: 407", "407"),
        ("", None),
        (None, None),
        ("Paid by card, no Aspire reference", None),
        ("Aspire Receipt Number: ", None),               # tag present, no number
    ],
)
def test_extract_receipt_number(note, expected):
    assert extract_receipt_number(note) == expected


def test_index_separates_tagged_from_manual_ap():
    bills = [
        {"Id": "1", "PrivateNote": "Aspire Receipt Number: 2615", "TotalAmt": 10.0},
        {"Id": "2", "PrivateNote": None, "TotalAmt": 99.0},          # manual A/P
        {"Id": "3", "PrivateNote": "insurance renewal", "TotalAmt": 5.0},
        {"Id": "4", "PrivateNote": "Aspire Receipt Number: 2616", "TotalAmt": 20.0},
    ]
    index, untagged = index_bills_by_receipt(bills)
    assert sorted(index) == ["2615", "2616"]
    assert untagged == 2


# -- period windowing ------------------------------------------------------


def test_qbo_window_widens_by_a_month_either_side():
    # Bill.TxnDate is the vendor's invoice date and can precede the receipt
    # period, so a same-month query would drop legitimate matches.
    assert qbo_window("2026-05") == ("2026-04-01", "2026-06-30")


def test_qbo_window_crosses_year_boundaries():
    assert qbo_window("2026-01") == ("2025-12-01", "2026-02-28")
    assert qbo_window("2025-12") == ("2025-11-01", "2026-01-31")


def test_qbo_window_handles_leap_february():
    assert qbo_window("2024-01") == ("2023-12-01", "2024-02-29")


# -- revision disambiguation ----------------------------------------------


def _rev_rows():
    """Receipt 2452 as it actually exists: an original plus a revision."""
    return [
        {"ReceiptID": 9001, "ReceiptNumber": 2452, "RevisionNumber": None,
         "MasterReceiptID": None, "ReceiptTotalCost": 1127.92,
         "ReceiptStatusName": "Approved", "SyncDate": "2026-05-19T21:05:11Z"},
        {"ReceiptID": 9002, "ReceiptNumber": 2452, "RevisionNumber": 1,
         "MasterReceiptID": 2451, "ReceiptTotalCost": 206.70,
         "ReceiptStatusName": "Approved", "SyncDate": "2026-05-19T21:06:00Z"},
    ]


def test_single_row_needs_no_disambiguation():
    rows = [{"ReceiptTotalCost": 100.0}]
    assert resolve_receipt(rows, None, 0.01) is rows[0]


def test_revision_resolved_by_amount_against_the_bill():
    # The phantom $921 variance during development came from picking the wrong
    # row here. The bill's amount is what breaks the tie.
    rows = _rev_rows()
    bill = {"TotalAmt": 1127.92}
    assert resolve_receipt(rows, bill, 0.01)["ReceiptID"] == 9001

    bill = {"TotalAmt": 206.70}
    assert resolve_receipt(rows, bill, 0.01)["ReceiptID"] == 9002


def test_unresolvable_revision_returns_none_rather_than_guessing():
    rows = _rev_rows()
    assert resolve_receipt(rows, {"TotalAmt": 500.00}, 0.01) is None   # matches neither
    assert resolve_receipt(rows, None, 0.01) is None                   # no bill at all


def test_ambiguous_revision_is_reported_not_silently_matched():
    findings, _ = match(_rev_rows(), [{"Id": "1", "TotalAmt": 500.00,
                                      "PrivateNote": "Aspire Receipt Number: 2452"}])
    assert [f.status for f in findings] == [AMBIGUOUS]
    assert "2 Aspire rows" in findings[0].detail


# -- the real May 2026 exceptions -----------------------------------------


def _receipt(num, cost, status="Approved", sync="2026-05-08T16:22:02Z"):
    return {"ReceiptID": 1000 + num, "ReceiptNumber": num,
            "ReceiptTotalCost": cost, "ReceiptStatusName": status,
            "SyncDate": sync, "RevisionNumber": None, "MasterReceiptID": None}


def _bill(bid, num, amt, vendor="V"):
    return {"Id": bid, "TotalAmt": amt, "VendorRef": {"name": vendor},
            "PrivateNote": f"Aspire Receipt Number: {num}"}


def test_clean_match():
    findings, counts = match([_receipt(2451, 190.69)], [_bill("1", 2451, 190.69)])
    assert [f.status for f in findings] == [MATCHED]
    assert counts["bills_tagged"] == 1
    assert counts["bills_untagged"] == 0


def test_amazon_penny_is_rounding_not_a_variance():
    # #2518: aspire 137.25 vs qbo 137.26 — tax rounding on sync, not a break.
    findings, _ = match([_receipt(2518, 137.25)], [_bill("1", 2518, 137.26, "Amazon")])
    assert [f.status for f in findings] == [ROUNDING]


def test_shady_brook_49_dollar_gap_is_a_real_variance():
    # #2464: aspire 88.40 vs qbo 137.40.
    findings, _ = match(
        [_receipt(2464, 88.40)],
        [_bill("1", 2464, 137.40, "SHADY BROOK FARM, INC.")],
    )
    assert [f.status for f in findings] == [AMOUNT_VARIANCE]
    assert findings[0].variance == -49.00
    assert findings[0].exposure == 49.00


def test_synced_but_absent_from_qbo():
    # #2505 $371.00 and #2531 $232.02: SyncDate set, nothing anywhere in QBO.
    findings, _ = match(
        [_receipt(2505, 371.00), _receipt(2531, 232.02)],
        [],
    )
    assert {f.status for f in findings} == {MISSING_IN_QBO}
    assert sum(f.exposure for f in findings) == 603.02


def test_approved_but_never_synced_is_distinguished_from_missing():
    # Different investigations: Aspire never sent it, versus sent and vanished.
    findings, _ = match([_receipt(2600, 50.0, sync=None)], [])
    assert [f.status for f in findings] == [NOT_SYNCED]


def test_unapproved_receipts_are_out_of_scope():
    # Approval is the sync trigger; including these invents phantom variances.
    receipts = [_receipt(2601, 10.0, status="Received"),
                _receipt(2602, 20.0, status="New")]
    findings, counts = match(receipts, [])
    assert findings == []
    assert counts["receipts_total"] == 2
    assert counts["receipts_approved"] == 0


def test_no_orphans_declared_without_a_known_receipt_range():
    """With nothing on the Aspire side there is no basis to call a bill an
    orphan, so it is reported as out of scope instead. Declaring orphans here is
    what produced 123 false positives on the first production run."""
    findings, counts = match([], [_bill("1", 9999, 42.0, "Ghost Vendor")])
    assert findings == []
    assert counts["bills_out_of_scope"] == 1


def test_manual_qbo_ap_is_never_a_variance():
    # 838 of 1,340 bills in 2026 are manual entries with no Aspire counterpart.
    bills = [
        _bill("1", 2451, 190.69),
        {"Id": "2", "TotalAmt": 26836.48, "PrivateNote": None,
         "VendorRef": {"name": "KEYSTONE HEALTH PLAN EAST"}},
        {"Id": "3", "TotalAmt": 189226.74, "PrivateNote": "parked dispute",
         "VendorRef": {"name": "Tree-Ex"}},
    ]
    findings, counts = match([_receipt(2451, 190.69)], bills)
    assert [f.status for f in findings] == [MATCHED]
    assert counts["bills_untagged"] == 2


# -- aggregate verdicts ----------------------------------------------------


def _tieout(receipts, bills):
    from dkc_finance_mart.analytics.ap_receipts import ApTieOut

    findings, counts = match(receipts, bills)
    return ApTieOut(period="2026-05", start_date="2026-05-01", end_date="2026-05-31",
                    qbo_from="2026-04-01", qbo_to="2026-06-30",
                    findings=findings, **counts)


def test_all_clean_passes():
    tie = _tieout([_receipt(2451, 190.69)], [_bill("1", 2451, 190.69)])
    assert tie.passes
    assert tie.exposure == 0.0
    assert tie.matched == 1


def test_rounding_alone_still_passes():
    tie = _tieout([_receipt(2518, 137.25)], [_bill("1", 2518, 137.26)])
    assert tie.passes
    assert tie.matched == 1


def test_breaks_fail_and_sort_by_exposure():
    receipts = [
        _receipt(2451, 190.69),          # clean
        _receipt(2505, 371.00),          # missing, largest exposure
        _receipt(2531, 232.02),          # missing
        _receipt(2464, 88.40),           # variance of 49.00, smallest
    ]
    bills = [_bill("1", 2451, 190.69), _bill("2", 2464, 137.40)]
    tie = _tieout(receipts, bills)

    assert not tie.passes
    assert tie.matched == 1
    assert tie.exposure == 371.00 + 232.02 + 49.00
    assert [f.receipt_number for f in tie.breaks] == ["2505", "2531", "2464"]


def test_as_dict_is_json_serialisable():
    import json

    tie = _tieout([_receipt(2505, 371.00)], [])
    payload = tie.as_dict()
    assert payload["exposure"] == 371.00
    assert payload["passes"] is False
    assert payload["counts"] == {MISSING_IN_QBO: 1}
    json.dumps(payload)   # must not raise


# -- orphan scoping (the asymmetric-window bug) ----------------------------


def test_adjacent_month_bills_are_not_orphans():
    """The first production run reported 123 orphans because bills were queried
    over 3 months while receipts covered 1. A receipt approved in an adjacent
    period belongs to that period's tie-out, not this one."""
    may = [_receipt(2451, 190.69)]
    wide = may + [_receipt(2300, 500.0), _receipt(2700, 600.0)]
    bills = [
        _bill("1", 2451, 190.69),   # this period, matches
        _bill("2", 2300, 500.0),    # April receipt
        _bill("3", 2700, 600.0),    # June receipt
    ]
    findings, counts = match(may, bills, known_receipts=wide)
    assert [f.status for f in findings] == [MATCHED]
    assert counts["bills_out_of_scope"] == 0


def test_bill_outside_the_receipt_range_is_out_of_scope_not_an_orphan():
    findings, counts = match(
        [_receipt(2451, 190.69)],
        [_bill("1", 2451, 190.69), _bill("2", 1200, 42.0)],   # 1200 predates window
        known_receipts=[_receipt(2451, 190.69), _receipt(2500, 1.0)],
    )
    assert [f.status for f in findings] == [MATCHED]
    assert counts["bills_out_of_scope"] == 1


def test_genuine_orphan_inside_the_range_is_still_reported():
    # Number falls inside the covered range but exists nowhere in Aspire.
    findings, _ = match(
        [_receipt(2451, 190.69)],
        [_bill("1", 2451, 190.69), _bill("2", 2460, 99.0, "Ghost")],
        known_receipts=[_receipt(2400, 1.0), _receipt(2451, 190.69), _receipt(2500, 1.0)],
    )
    statuses = {f.status for f in findings}
    assert ORPHAN_IN_QBO in statuses
    orphan = [f for f in findings if f.status == ORPHAN_IN_QBO][0]
    assert orphan.receipt_number == "2460"
    assert "deleted or re-numbered" in orphan.detail


def test_receipt_number_scope_range():
    from dkc_finance_mart.analytics.ap_receipts import receipt_number_scope

    known, lo, hi = receipt_number_scope(
        [_receipt(2451, 1.0), _receipt(2300, 1.0), _receipt(2700, 1.0)]
    )
    assert (lo, hi) == (2300, 2700)
    assert known == {"2451", "2300", "2700"}


def test_receipt_number_scope_handles_empty():
    from dkc_finance_mart.analytics.ap_receipts import receipt_number_scope

    assert receipt_number_scope([]) == (set(), None, None)


def test_revision_created_in_a_later_month_is_still_resolved():
    """#2551: original 1,573.23 created 2026-05-29, revised to 51.20 on
    2026-06-02. Resolving against the narrow May set alone compared the
    superseded row to a current bill and reported a phantom 1,522 variance."""
    original = {"ReceiptID": 2554, "ReceiptNumber": 2551, "RevisionNumber": None,
                "MasterReceiptID": None, "ReceiptTotalCost": 1573.23,
                "ReceiptStatusName": "Approved", "SyncDate": "2026-05-29T10:00:00Z"}
    revision = {"ReceiptID": 2560, "ReceiptNumber": 2551, "RevisionNumber": 1,
                "MasterReceiptID": 2554, "ReceiptTotalCost": 51.20,
                "ReceiptStatusName": "Approved", "SyncDate": "2026-06-02T10:00:00Z"}
    bill = _bill("1", 2551, 51.20, "FEENEY'S WHOLESALE NURSERY, INC.")

    # Narrow (May) sees only the original; wide (Apr-Jun) sees both.
    findings, _ = match([original], [bill], known_receipts=[original, revision])
    assert [f.status for f in findings] == [MATCHED]


def test_scope_still_comes_from_the_narrow_period():
    """A receipt approved only in the wide window must not be pulled into this
    period's tie-out just because it is visible."""
    may = [_receipt(2451, 190.69)]
    wide = may + [_receipt(2700, 5000.0)]
    findings, _ = match(may, [_bill("1", 2451, 190.69)], known_receipts=wide)
    assert [f.receipt_number for f in findings] == ["2451"]


# -- multiple bills per receipt (the wrong-bill-selection bug) --------------


from dkc_finance_mart.analytics.ap_receipts import DUPLICATE_BILLS, best_pairing


def _bill_dn(bid, num, amt, doc, vendor="V"):
    b = _bill(bid, num, amt, vendor)
    b["DocNumber"] = doc
    return b


def test_best_pairing_prefers_the_amount_match_over_the_first_bill():
    """#2515 had bills of 127.20 and 901.00 tagged with the same receipt. QBO
    returns them in arbitrary order; taking the first reported a phantom 773.80
    variance against a receipt that actually ties exactly."""
    receipt = {"ReceiptNumber": 2515, "ReceiptTotalCost": 901.00,
               "VendorInvoiceNum": "360099", "ReceiptStatusName": "Approved"}
    wrong = _bill_dn("1", 2515, 127.20, "")
    right = _bill_dn("2", 2515, 901.00, "360099")

    for candidates in ([wrong, right], [right, wrong]):     # order must not matter
        r, b = best_pairing([receipt], candidates, 0.05)
        assert b is right


def test_best_pairing_falls_back_to_the_vendor_invoice_number():
    # Amounts disagree, but DocNumber == VendorInvoiceNum identifies the bill,
    # so this is a real variance rather than a mis-pairing.
    receipt = {"ReceiptNumber": 2464, "ReceiptTotalCost": 88.40,
               "VendorInvoiceNum": "T01-1064718", "ReceiptStatusName": "Approved"}
    decoy = _bill_dn("1", 2464, 500.00, "T01-9999999")
    right = _bill_dn("2", 2464, 137.40, "T01-1064718")

    r, b = best_pairing([receipt], [decoy, right], 0.05)
    assert b is right


def test_duplicate_bills_are_reported_with_the_extras_as_exposure():
    """#2458: three bills (264.47, 88.40, 49.00) for one 264.47 receipt. The
    matched one ties; 88.40 + 49.00 is cost in QBO with no receipt behind it."""
    receipt = {"ReceiptNumber": 2458, "ReceiptTotalCost": 264.47,
               "VendorInvoiceNum": "T01-1060750", "ReceiptStatusName": "Approved",
               "SyncDate": "2026-05-07T00:00:00Z"}
    bills = [
        _bill_dn("1", 2458, 88.40, "T01-1062198", "SHADY BROOK FARM, INC."),
        _bill_dn("2", 2458, 49.00, "T01-1062191", "SHADY BROOK FARM, INC."),
        _bill_dn("3", 2458, 264.47, "T01-1060750", "SHADY BROOK FARM, INC."),
    ]
    findings, _ = match([receipt], bills)
    statuses = {f.status for f in findings}
    assert statuses == {MATCHED, DUPLICATE_BILLS}

    dupe = [f for f in findings if f.status == DUPLICATE_BILLS][0]
    assert dupe.exposure == 137.40          # 88.40 + 49.00
    assert "3 bills tagged" in dupe.detail


def test_single_bill_produces_no_duplicate_finding():
    findings, _ = match([_receipt(2451, 190.69)], [_bill("1", 2451, 190.69)])
    assert [f.status for f in findings] == [MATCHED]
