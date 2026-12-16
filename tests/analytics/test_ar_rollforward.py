"""A/R roll-forward arithmetic. No network, no credentials.

Figures are the real January 2026 close and the May 2026 journal entries, so a
regression here means the extract stopped reproducing a reconciliation that was
done by hand and checked.
"""

from __future__ import annotations

import pytest

from dkc_finance_mart.analytics.ar_rollforward import (
    AspireFlows,
    ArRollforward,
    is_voided,
    split_ar_journal_lines,
    summarize_aspire,
    summarize_invoices,
    summarize_payments,
)
from dkc_finance_mart.connectors.qbo.reports import row_total


# -- the void flag is a character, not a boolean ---------------------------


@pytest.mark.parametrize(
    "flag,expected",
    [
        ("N", False),        # the real value on all 323 open invoices
        ("n", False),
        ("Y", True),
        ("y", True),
        (None, False),
        ("", False),
        (False, False),
        (True, True),
    ],
)
def test_is_voided_handles_the_character_flag(flag, expected):
    """'N' is a truthy string in Python, so a plain truthiness test reports every
    invoice as voided — which it did, for all 323, during development."""
    assert is_voided({"InvoiceVoid": flag}) is expected


def test_voided_invoices_are_excluded_from_the_total():
    invoices = [
        {"Amount": 100.0, "InvoiceVoid": "N"},
        {"Amount": 250.0, "InvoiceVoid": "N"},
        {"Amount": 999.0, "InvoiceVoid": "Y"},
    ]
    total, count, voided = summarize_invoices(invoices)
    assert total == 350.0
    assert count == 2
    assert voided == 1


# -- payments, cash versus non-cash ---------------------------------------


HAND_CLOSE_DATE = "2026-07-18"   # when the January reconciliation was prepared


def _pmt(kind, amount, allocated):
    """A payment carrying one allocation. A/R is relieved when the allocation is
    created, which is what PaymentAllocations records."""
    return {
        "PaymentType": kind,
        "PaymentAmount": amount,
        "PaymentAllocations": [
            {"Amount": amount, "CreatedDateTime": allocated + "T12:00:00Z"}
        ],
    }


def _january_payments():
    """January 2026 as it really is.

    212 payments were applied by 2026-07-18 (the hand close), totalling
    1,094,975.54. Seven more January credit memos were applied afterwards —
    six on 2026-07-31 and one on 2026-08-11 — bringing today's total to
    1,099,463.57. Only ONE of the 38 credit memos was applied inside January.
    """
    late = [996.75, 850.00, 700.00, 1145.00, 125.00, 616.28, 55.00]  # = 4,488.03
    return (
        [_pmt("Check", 709347.28 / 120, "2026-01-15")] * 120
        + [_pmt("EFT", 318700.35 / 53, "2026-01-20")] * 53
        + [_pmt("Credit Card", 10398.14 / 7, "2026-01-22")] * 7
        + [_pmt("Cash", 2100.00, "2026-01-27")]
        + [_pmt("Credit Memo", 54429.77 / 31, "2026-02-02")] * 31
        + [_pmt("Credit Memo", amt, "2026-07-31" if amt != 55.00 else "2026-08-11")
           for amt in late]
    )


def test_as_of_the_hand_close_reproduces_its_figures_exactly():
    total, count, non_cash, non_cash_count, by_type = summarize_payments(
        _january_payments(), as_of=HAND_CLOSE_DATE
    )
    assert count == 212
    assert total == pytest.approx(1094975.54, abs=0.01)
    assert non_cash == pytest.approx(54429.77, abs=0.01)
    assert non_cash_count == 31
    assert by_type["Check"] == pytest.approx(709347.28, abs=0.01)
    assert by_type["EFT"] == pytest.approx(318700.35, abs=0.01)


def test_current_state_includes_the_seven_late_allocations():
    total, count, non_cash, non_cash_count, _ = summarize_payments(
        _january_payments(), as_of=None
    )
    assert count == 219
    assert total == pytest.approx(1099463.57, abs=0.01)
    assert non_cash == pytest.approx(58917.80, abs=0.01)
    assert non_cash_count == 38
    # The whole difference is credit memos applied after the close was prepared.
    assert total - 1094975.54 == pytest.approx(4488.03, abs=0.01)


def test_allocations_are_summed_not_face_amounts():
    """Face amount and applied amount diverge, and only the applied amount
    relieves A/R. A payment whose allocation falls outside as_of contributes
    nothing even though PaymentAmount is non-zero."""
    payments = [_pmt("Credit Memo", 5000.00, "2026-09-01")]
    total, count, _, _, by_type = summarize_payments(payments, as_of="2026-07-18")
    assert (total, count, by_type) == (0.0, 0, {})


def test_credit_memos_are_excluded_from_the_cash_subtotal():
    # They reduce A/R so they belong in the roll-forward, but they never reach
    # the bank and must not be expected in deposits.
    flows = summarize_aspire([], _january_payments(), as_of=HAND_CLOSE_DATE)
    assert flows.cash_payments == pytest.approx(1040545.77, abs=0.01)


def test_unknown_payment_type_is_treated_as_cash():
    _, _, non_cash, _, by_type = summarize_payments(
        [_pmt(None, 10.0, "2026-01-05")]
    )
    assert non_cash == 0.0
    assert by_type == {"Unknown": 10.0}


def test_partially_allocated_payment_counts_only_what_was_applied():
    payment = {
        "PaymentType": "Check", "PaymentAmount": 1000.00,
        "PaymentAllocations": [
            {"Amount": 400.00, "CreatedDateTime": "2026-01-10T00:00:00Z"},
            {"Amount": 600.00, "CreatedDateTime": "2026-09-01T00:00:00Z"},
        ],
    }
    total, count, _, _, _ = summarize_payments([payment], as_of="2026-07-18")
    assert (total, count) == (400.00, 1)


# -- journal line attribution and the EOM split ---------------------------


AR_ID = "84"


def _eom_entry():
    """JE 129976, 2026-05-31: one A/R debit line of 796,471.89."""
    return {
        "Id": "129976",
        "TxnDate": "2026-05-31",
        "Line": [
            {"Amount": 796471.89, "JournalEntryLineDetail": {
                "PostingType": "Debit", "AccountRef": {"value": AR_ID}}},
            {"Amount": 663931.28, "JournalEntryLineDetail": {
                "PostingType": "Credit", "AccountRef": {"value": "300"}}},
            {"Amount": 125072.09, "JournalEntryLineDetail": {
                "PostingType": "Credit", "AccountRef": {"value": "553"}}},
        ],
    }


def _payment_batch_entry():
    """JE 129806, 2026-05-29: eleven per-transaction A/R lines with bank charges
    netted against revenue — an electronic-payment batch, not the export."""
    return {
        "Id": "129806",
        "TxnDate": "2026-05-29",
        "Line": (
            [{"Amount": 2683.10 / 11, "JournalEntryLineDetail": {
                "PostingType": "Debit", "AccountRef": {"value": AR_ID}}}] * 11
            + [{"Amount": 5.25, "JournalEntryLineDetail": {
                "PostingType": "Debit", "AccountRef": {"value": "900"}}}]
        ),
    }


def test_eom_export_is_separated_from_mid_period_postings():
    eom, eom_n, other, other_n, lines = split_ar_journal_lines(
        [_eom_entry(), _payment_batch_entry()], AR_ID, "2026-05-31"
    )
    assert eom == 796471.89
    assert eom_n == 1
    assert other == pytest.approx(2683.10, abs=0.01)
    assert other_n == 1
    assert lines == 12          # 1 from the export, 11 from the batch


def test_credits_reduce_ar():
    entry = {"Id": "1", "TxnDate": "2026-05-15", "Line": [
        {"Amount": 5000.0, "JournalEntryLineDetail": {
            "PostingType": "Credit", "AccountRef": {"value": AR_ID}}}]}
    eom, _, other, _, _ = split_ar_journal_lines([entry], AR_ID, "2026-05-31")
    assert eom == 0.0
    assert other == -5000.0


def test_other_accounts_are_ignored():
    entry = {"Id": "1", "TxnDate": "2026-05-31", "Line": [
        {"Amount": 999.0, "JournalEntryLineDetail": {
            "PostingType": "Debit", "AccountRef": {"value": "999"}}}]}
    assert split_ar_journal_lines([entry], AR_ID, "2026-05-31") == (0.0, 0, 0.0, 0, 0)


# -- AgedReceivables row lookup -------------------------------------------


def _aged_receivables():
    """Raw QBO AgedReceivables shape: customers as Data rows."""
    return {
        "Rows": {"Row": [
            {"type": "Data", "ColData": [
                {"value": "Aspire System", "id": "1"}, {"value": "2680872.55"}]},
            {"type": "Data", "ColData": [
                {"value": "Southgate Commons", "id": "2"}, {"value": "7399.00"}]},
            {"Summary": {"ColData": [
                {"value": "TOTAL"}, {"value": "2748265.51"}]}},
        ]},
    }


def test_row_total_isolates_the_aspire_customer():
    # Total A/R was 2,748,265.51; the Aspire slice was 2,680,872.55. Rolling
    # forward the total would carry 67,392.96 of unrelated customers.
    assert row_total(_aged_receivables(), "Aspire System") == 2680872.55
    assert row_total(_aged_receivables(), "Southgate Commons") == 7399.00


def test_row_total_raises_on_a_missing_customer():
    with pytest.raises(KeyError):
        row_total(_aged_receivables(), "Aspire Sytem")   # typo must not read zero


# -- the January 2026 close ------------------------------------------------


def _january() -> ArRollforward:
    """The real close: beginning 1,494,601.98, invoiced 2,279,901.11, payments
    1,094,975.54, ending 2,680,872.55 — leaving 1,345.00 open."""
    flows = AspireFlows(
        invoiced=2279901.11, invoice_count=366, voided_excluded=0,
        payments=1094975.54, payment_count=212,
        non_cash=54429.77, non_cash_count=31,
    )
    return ArRollforward(
        period="2026-01", start_date="2026-01-01", end_date="2026-01-31",
        customer="Aspire System", ar_account="Accounts Receivable",
        ar_account_id=AR_ID, aspire=flows,
        qbo_open=1494601.98, qbo_close=2680872.55,
        eom_movement=1186270.57, eom_entries=1,
        other_movement=0.0, other_entries=0, ar_line_count=1,
    )


def test_january_reproduces_the_known_1345_variance():
    roll = _january()
    assert roll.aspire.net_movement == 1184925.57
    assert roll.qbo_movement == 1186270.57
    assert roll.implied_close == 2679527.55
    assert roll.variance == 1345.00
    assert not roll.passes


def test_a_clean_period_passes():
    roll = _january()
    roll.qbo_close = round(roll.qbo_open + roll.aspire.net_movement, 2)
    assert roll.variance == 0.0
    assert roll.passes


def test_tolerance_absorbs_sub_dollar_drift():
    roll = _january()
    roll.qbo_close = round(roll.qbo_open + roll.aspire.net_movement + 0.40, 2)
    assert roll.variance == 0.40
    assert roll.passes


def test_mid_period_postings_are_surfaced_separately():
    """The diagnostic leg: movement outside the month-end export is exactly what
    reconciling against the summary entry alone would miss."""
    roll = _january()
    roll.eom_movement = 1183587.47
    roll.other_movement = 2683.10
    roll.other_entries = 1
    assert roll.journal_movement == 1186270.57
    assert roll.unexplained_by_eom == 2683.10


def test_charges_are_compared_against_invoiced_not_balance_movement():
    """Payments reach QBO as Payment transactions, not journal entries, so the
    charge side must be measured against Aspire invoiced. Comparing it to balance
    movement produced a meaningless -1,081,398.81 on the first production run."""
    roll = _january()
    roll.eom_movement = 2279901.11        # equals Aspire invoiced
    roll.other_movement = 0.0
    assert roll.charges_vs_invoiced == 0.0

    roll.other_movement = 42198.04        # a real mid-period posting
    assert roll.charges_vs_invoiced == 42198.04


def test_as_dict_is_json_serialisable():
    import json

    payload = _january().as_dict()
    assert payload["variance"] == 1345.00
    assert payload["aspire_cash_payments"] == pytest.approx(1040545.77, abs=0.01)
    json.dumps(payload)


# -- untyped data rows (the 2-of-52 parser bug) ----------------------------


def test_row_total_reads_rows_that_omit_the_type_field():
    """Top-level customer rows on CustomerBalance carry ColData with NO "type"
    key. Requiring type == "Data" found 2 rows out of 52 and raised KeyError on
    a customer that was plainly present."""
    report = {
        "Rows": {"Row": [
            # untyped top-level row — the real shape
            {"ColData": [{"value": "Aspire System", "id": "17457"},
                         {"value": "2680872.55"}]},
            # a section whose child IS tagged
            {"type": "Section",
             "Header": {"ColData": [{"value": "Anup Sharma", "id": "17741"}]},
             "Rows": {"Row": [
                 {"type": "Data",
                  "ColData": [{"value": "Anup Sharma_Prune_8/1/23", "id": "17969"},
                              {"value": "1.00"}]}]},
             "Summary": {"ColData": [{"value": "Total Anup Sharma"},
                                     {"value": "1.00"}]}},
        ]},
    }
    assert row_total(report, "Aspire System") == 2680872.55
    assert row_total(report, "Anup Sharma_Prune_8/1/23") == 1.00

    # Summary rows must still be excluded, or section totals double count.
    with pytest.raises(KeyError):
        row_total(report, "Total Anup Sharma")


def test_balance_sheet_rows_still_parse():
    """The same fix must not change BalanceSheet behaviour, which over_under
    depends on."""
    report = {"Rows": {"Row": [
        {"type": "Section",
         "Header": {"ColData": [{"value": "Other Current Liabilities"}]},
         "Rows": {"Row": [
             {"type": "Data", "ColData": [{"value": "Over/Under Aspire", "id": "553"},
                                          {"value": "-57916.66"}]}]},
         "Summary": {"ColData": [{"value": "Total Other Current Liabilities"},
                                 {"value": "682650.62"}]}}]}}
    assert row_total(report, "Over/Under Aspire") == -57916.66
    with pytest.raises(KeyError):
        row_total(report, "Total Other Current Liabilities")
