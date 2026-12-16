"""Weekly cash reconciliation. No network, no credentials."""

from __future__ import annotations

import datetime as dt

import pytest

from dkc_finance_mart.connectors.config import Settings
from dkc_finance_mart.analytics import cash_flow
from dkc_finance_mart.analytics.cash_recon import (
    BankRoll,
    Deposit,
    DepositTie,
    aspire_deposits,
    forecast_vs_actual,
    format_report,
    last_completed_week,
    match_deposits,
    qbo_deposits,
    run,
    split_undeposited,
    summarize_receipts,
    week_bounds,
)
from dkc_finance_mart.connectors.qbo.reports import LedgerLine, iter_ledger_lines

PCB, WF = "Penn Community", "Wells Fargo Checking-8896"


# -- week maths ------------------------------------------------------------


def test_week_bounds_is_seven_days_inclusive():
    assert week_bounds("2026-09-21") == ("2026-09-21", "2026-09-27")
    assert week_bounds("2026-12-28") == ("2026-12-28", "2027-01-03")


def test_week_bounds_rejects_bad_input():
    with pytest.raises(ValueError):
        week_bounds("2026-09")


@pytest.mark.parametrize(
    "today,expected",
    [
        (dt.date(2026, 9, 28), "2026-09-21"),   # Monday: the week ending yesterday
        (dt.date(2026, 9, 27), "2026-09-14"),   # Sunday: this week is not over
        (dt.date(2026, 10, 1), "2026-09-21"),
    ],
)
def test_last_completed_week(today, expected):
    assert last_completed_week(today) == expected


# -- ledger parsing --------------------------------------------------------


def _col(key, title=""):
    return {"ColTitle": title, "MetaData": [{"Name": "ColKey", "Value": key}]}


def _line(date, kind, name, split, amount):
    return {"type": "Data", "ColData": [
        {"value": date}, {"value": kind}, {"value": ""}, {"value": name},
        {"value": ""}, {"value": split}, {"value": amount},
    ]}


def _section(name, account_id, rows):
    return {
        "type": "Section",
        "Header": {"ColData": [{"value": name, "id": account_id}]},
        "Rows": {"Row": rows},
        "Summary": {"ColData": [{"value": f"Total for {name}"}, {"value": "999999"}]},
    }


def _ledger_fixture() -> dict:
    return {
        "Columns": {"Column": [
            _col("tx_date"), _col("txn_type"), _col("doc_num"), _col("name"),
            _col("memo"), _col("split_acc"), _col("subt_nat_amount"),
        ]},
        "Rows": {"Row": [
            _section(PCB, "35", [
                {"type": "Data", "ColData": [{"value": "Beginning Balance"}] + [{"value": ""}] * 5
                 + [{"value": "150000.00"}]},
                _line("2026-08-10", "Deposit", "", "Undeposited Funds", "25,000.00"),
                _line("2026-08-11", "Bill Payment (Check)", "NAPA", "Accounts Payable", "-3500.00"),
                _line("2026-08-12", "Transfer", "", WF, "(5,000.00)"),
            ]),
            _section(WF, "36", [
                _line("2026-08-12", "Transfer", "", PCB, "5000.00"),
                _line("2026-08-14", "Payroll Check", "Crew", "-Split-", "-12000.00"),
            ]),
        ]},
    }


def test_ledger_lines_skip_beginning_balance_and_summaries():
    lines = list(iter_ledger_lines(_ledger_fixture()))
    assert len(lines) == 5
    assert all(line.txn_date.startswith("2026-") for line in lines)
    assert 999999 not in {line.amount for line in lines}


def test_ledger_lines_are_attributed_to_their_account_section():
    lines = list(iter_ledger_lines(_ledger_fixture()))
    assert [line.account_id for line in lines] == ["35", "35", "35", "36", "36"]
    assert lines[2].split_account == WF
    assert lines[2].amount == -5000.00   # parenthesised negative
    assert lines[0].amount == 25000.00   # thousands separator


def test_ledger_without_amount_column_raises():
    report = {"Columns": {"Column": [_col("tx_date")]}, "Rows": {"Row": []}}
    with pytest.raises(KeyError):
        list(iter_ledger_lines(report))


# -- deposit matching ------------------------------------------------------


def _a(id_, date, amount, sent=True):
    return Deposit("aspire", id_, date, amount, sent=sent)


def _q(id_, date, amount, account=PCB):
    return Deposit("qbo", id_, date, amount, account=account)


def test_matching_pairs_exact_amounts_and_leaves_the_rest():
    matches, lone_a, lone_q = match_deposits(
        [_a("1", "2026-08-10", 100.00), _a("2", "2026-08-11", 200.00)],
        [_q("q1", "2026-08-10", 100.00), _q("q2", "2026-08-11", 200.01)],
    )
    assert [(a.id, q.id) for a, q in matches] == [("1", "q1")]
    assert [d.id for d in lone_a] == ["2"]      # one cent off is a different deposit
    assert [d.id for d in lone_q] == ["q2"]


def test_matching_prefers_the_nearest_date_among_equal_amounts():
    matches, _, lone_q = match_deposits(
        [_a("1", "2026-08-12", 500.00)],
        [_q("far", "2026-08-10", 500.00), _q("near", "2026-08-12", 500.00)],
    )
    assert matches[0][1].id == "near"
    assert [d.id for d in lone_q] == ["far"]


def test_matching_respects_the_day_window():
    matches, lone_a, _ = match_deposits(
        [_a("1", "2026-08-10", 500.00)], [_q("q", "2026-08-14", 500.00)], match_days=3,
    )
    assert matches == [] and len(lone_a) == 1


def _tie(aspire, qbo, match_days=3):
    matches, lone_a, lone_q = match_deposits(aspire, qbo, match_days)
    return DepositTie("2026-08-10", "2026-08-16", matches, lone_a, lone_q, aspire, qbo)


def test_tie_separates_missing_pending_timing_and_qbo_only():
    tie = _tie(
        aspire=[
            _a("ok", "2026-08-11", 1000.00),
            _a("missing", "2026-08-12", 2500.00),
            _a("pending", "2026-08-15", 800.00, sent=False),
            _a("late", "2026-08-16", 300.00),              # QBO dated the 18th
            _a("outside", "2026-08-08", 999.00),            # prior week, ignored
        ],
        qbo=[
            _q("q-ok", "2026-08-11", 1000.00),
            _q("q-late", "2026-08-18", 300.00),
            _q("q-loan", "2026-08-13", 50000.00),
        ],
    )
    assert [d.id for d in tie.missing_in_qbo] == ["missing"]
    assert tie.missing_total == 2500.00
    assert [d.id for d in tie.pending] == ["pending"]
    assert [(a.id, q.id) for a, q in tie.timing] == [("late", "q-late")]
    assert [d.id for d in tie.qbo_only] == ["q-loan"]
    assert tie.aspire_total == 4600.00     # the prior-week deposit is excluded
    assert tie.qbo_total == 51000.00       # the 18th is excluded
    assert tie.matched_in_week == 2


def _qbo_row(id_, date, lines):
    return {"Id": id_, "TxnDate": date, "TotalAmt": sum(amount for _, amount in lines),
            "DepositToAccountRef": {"name": PCB},
            "Line": [{"Amount": amount, "DepositLineDetail": {"CheckNum": ref} if ref else {}}
                     for ref, amount in lines]}


def test_qbo_deposit_is_split_by_the_aspire_id_stamped_on_its_lines():
    """The shape of QBO 133070 on 2026-09-25: four Aspire deposits and three
    payments entered in QBO directly, banked as one deposit."""
    items = qbo_deposits([_qbo_row("133070", "2026-09-25", [
        ("1469", 68_980.58), ("1470", 1_932.49), (None, 15_990.00), (None, 2_140.20),
    ])])
    assert {(d.aspire_id, d.amount) for d in items} == {
        ("1469", 68_980.58), ("1470", 1_932.49), ("", 18_130.20)}
    assert sum(d.amount for d in items) == pytest.approx(89_043.27)


def test_stamped_lines_match_by_id_even_when_the_amount_is_wrong():
    qbo = qbo_deposits([_qbo_row("q", "2026-09-21", [("1465", 59_800.00), (None, 2_699.60)])])
    tie = DepositTie("2026-09-21", "2026-09-27", *match_deposits(
        [_a("1465", "2026-09-21", 59_837.51)], qbo), [_a("1465", "2026-09-21", 59_837.51)], qbo)
    assert [(a.id, q.amount) for a, q in tie.amount_differences] == [("1465", 59_800.00)]
    assert tie.difference_total == 37.51
    assert tie.missing_in_qbo == []
    assert [d.amount for d in tie.qbo_only] == [2_699.60]    # the unstamped remainder


def test_stamped_lines_across_two_qbo_deposits_are_combined():
    qbo = qbo_deposits([_qbo_row("q1", "2026-09-21", [("1465", 50_000.00)]),
                        _qbo_row("q2", "2026-09-22", [("1465", 9_837.51)])])
    matches, lone_a, lone_q = match_deposits([_a("1465", "2026-09-21", 59_837.51)], qbo)
    assert [(q.id, q.amount) for _, q in matches] == [("q1+q2", 59_837.51)]
    assert lone_a == [] and lone_q == []


def test_a_stamped_line_is_never_used_for_amount_matching():
    """A line stamped for Aspire 1470 must not satisfy Aspire 1999 just because
    the amounts coincide."""
    qbo = qbo_deposits([_qbo_row("q", "2026-09-25", [("1470", 500.00)])])
    matches, lone_a, _ = match_deposits(
        [_a("1470", "2026-09-25", 500.00), _a("1999", "2026-09-25", 500.00)], qbo)
    assert [a.id for a, _ in matches] == ["1470"]
    assert [d.id for d in lone_a] == ["1999"]


def test_deposit_rows_are_read_from_both_apis():
    [a] = aspire_deposits([{
        "BankDepositID": 77, "DepositDate": "2026-08-11T00:00:00",
        "DepositAmount": 1234.5, "DateSentToAccounting": None, "BranchName": "Main",
    }])
    assert (a.id, a.date, a.amount, a.sent) == ("77", "2026-08-11", 1234.50, False)
    [q] = qbo_deposits([{
        "Id": "9", "TxnDate": "2026-08-11", "TotalAmt": 1234.5,
        "DepositToAccountRef": {"value": "35", "name": PCB},
    }])
    assert (q.id, q.amount, q.account) == ("9", 1234.50, PCB)


# -- receipts --------------------------------------------------------------


def test_receipts_exclude_credit_memos_and_flag_undeposited():
    summary = summarize_receipts([
        {"PaymentType": "Check", "PaymentAmount": 1000.0, "BankDepositID": 5},
        {"PaymentType": "Check", "PaymentAmount": 400.0, "BankDepositID": None},
        {"PaymentType": "Credit Memo", "PaymentAmount": 250.0, "BankDepositID": None},
    ])
    assert (summary.cash_total, summary.cash_count) == (1400.0, 2)
    assert summary.non_cash_total == 250.0
    assert summary.undeposited_total == 400.0   # the credit memo is never deposited


# -- bank roll -------------------------------------------------------------


def _ll(amount, kind="Deposit", split="", account_id="35"):
    return LedgerLine(account_id, PCB, "2026-08-11", kind, "", "", "", amount, split)


def test_bank_roll_ties_when_lines_explain_the_movement():
    roll = BankRoll(PCB, "35", 100_000.0, 121_500.0, [_ll(25_000.0), _ll(-3_500.0, "Check")])
    assert roll.movement == 21_500.0 and roll.gap == 0.0 and roll.passes
    assert roll.by_txn_type() == {"Check": (0.0, -3500.0), "Deposit": (25000.0, 0.0)}


def test_bank_roll_gap_when_a_line_is_missing():
    roll = BankRoll(PCB, "35", 100_000.0, 121_500.0, [_ll(25_000.0)])
    assert roll.gap == -3_500.0 and not roll.passes


# -- forecast vs actual ----------------------------------------------------


def _rolls():
    pcb = BankRoll(PCB, "35", 0.0, 0.0, [
        _ll(60_000.0, "Deposit"),
        _ll(-3_500.0, "Bill Payment (Check)"),
        _ll(-5_000.0, "Transfer", split=WF),
        _ll(10_000.0, "Journal Entry"),
    ])
    wf = BankRoll(WF, "36", 0.0, 0.0, [
        _ll(5_000.0, "Transfer", split=PCB, account_id="36"),
        _ll(-70_000.0, "Payroll Check", split="-Split-", account_id="36"),
    ])
    return [pcb, wf]


def test_forecast_vs_actual_against_the_real_snapshot():
    """Week 1 of 2026-08-11 plans 64,750 in (14,750 checks + 50,000 monthly)
    and 78,500 of bills."""
    flow = cash_flow.load("analytics/cashflow/2026-08-11.yml")
    result = forecast_vs_actual(flow, "2026-08-10", _rolls())
    assert result["week"] == 1
    assert result["forecast_receipts"] == pytest.approx(64_750.0)
    assert result["actual_receipts"] == 60_000.0
    assert result["receipts_variance"] == -4_750.0
    assert result["forecast_bills"] == pytest.approx(78_500.0)
    assert result["actual_disbursements"] == 73_500.0       # the transfer is excluded
    assert result["actual_other_inflows"] == 10_000.0
    assert result["actual_net"] == -3_500.0
    assert result["forecast_net"] == pytest.approx(-13_750.0)
    assert result["internal_transfers_net"] == 0.0


def test_forecast_week_not_in_snapshot_returns_none():
    flow = cash_flow.load("analytics/cashflow/2026-08-11.yml")
    assert forecast_vs_actual(flow, "2026-11-02", _rolls()) is None


# -- orchestration with fakes ----------------------------------------------


def _balance_sheet(balances: dict) -> dict:
    return {"Rows": {"Row": [
        {"type": "Data", "ColData": [{"value": name}, {"value": str(amount)}]}
        for name, amount in balances.items()
    ]}}


class FakeQBO:
    def __init__(self):
        self.balances = {
            "2026-08-09": {PCB: 150_000.0, WF: 10_000.0},
            "2026-08-16": {PCB: 166_500.0, WF: 3_000.0},
        }

    def find_account(self, name):
        return {"Id": {PCB: "35", WF: "36"}[name]}

    def balance_sheet(self, as_of):
        return _balance_sheet(self.balances[as_of])

    def account_ledger(self, start, end, account_ids):
        assert (start, end) == ("2026-08-10", "2026-08-16")
        assert sorted(account_ids) == ["35", "36"]
        return _ledger_fixture()

    def deposits(self, start, end):
        assert (start, end) == ("2026-08-07", "2026-08-19")   # padded by match_days
        return [{"Id": "q1", "TxnDate": "2026-08-10", "TotalAmt": 25_000.0,
                 "DepositToAccountRef": {"name": PCB}}]


class FakeAspire:
    def __init__(self, deposits):
        self._deposits = deposits

    def bank_deposits(self, start, end):
        return self._deposits

    def payments(self, start, end):
        return [{"PaymentType": "Check", "PaymentAmount": 25_000.0, "BankDepositID": 1}]


SETTINGS = Settings(
    realm_id="1", minor_version=75, accounts={"bank": [PCB, WF]},
    exclusions={}, aspire_adjustment_sign=1,
)


def test_run_end_to_end_ties():
    aspire = FakeAspire([{"BankDepositID": 1, "DepositDate": "2026-08-10",
                          "DepositAmount": 25_000.0, "DateSentToAccounting": "2026-08-10"}])
    recon = run("2026-08-10", FakeQBO(), aspire, settings=SETTINGS,
                cash_flow=cash_flow.load("analytics/cashflow/2026-08-11.yml"))

    assert recon.passes and not recon.has_pending
    assert [roll.gap for roll in recon.rolls] == [0.0, 0.0]
    assert recon.forecast["actual_receipts"] == 25_000.0
    report = format_report(recon)
    assert "[PASS]" in report and "Forecast vs actual" in report
    assert recon.as_dict()["deposits"]["matched"] == 1


def test_run_reports_a_deposit_missing_from_qbo():
    aspire = FakeAspire([
        {"BankDepositID": 1, "DepositDate": "2026-08-10", "DepositAmount": 25_000.0,
         "DateSentToAccounting": "2026-08-10"},
        {"BankDepositID": 2, "DepositDate": "2026-08-13", "DepositAmount": 4_200.0,
         "DateSentToAccounting": "2026-08-13"},
    ])
    recon = run("2026-08-10", FakeQBO(), aspire, settings=SETTINGS)
    assert not recon.passes
    assert recon.deposits.missing_total == 4_200.0
    assert "[VARIANCE]" in format_report(recon)


def test_run_raises_when_a_bank_account_is_missing():
    qbo = FakeQBO()
    qbo.find_account = lambda name: None
    with pytest.raises(KeyError):
        run("2026-08-10", qbo, FakeAspire([]), settings=SETTINGS)


# -- workbook export -------------------------------------------------------


def _recon_with_positions():
    aspire = FakeAspire([
        {"BankDepositID": 1, "DepositDate": "2026-08-10", "DepositAmount": 25_000.0,
         "DateSentToAccounting": "2026-08-10"},
        {"BankDepositID": 2, "DepositDate": "2026-08-13", "DepositAmount": 4_200.0,
         "DateSentToAccounting": "2026-08-13"},
    ])
    qbo = FakeQBO()
    qbo.balances["2026-08-16"].update({
        "American Express Gold": 20_708.53,
        "WF - Line of Credit": 87_558.19,
        "Penn Community Bank - New LOC": 250_000.0,
    })
    flow = cash_flow.load("analytics/cashflow/2026-08-11.yml")
    return run("2026-08-10", qbo, aspire, settings=SETTINGS, cash_flow=flow), flow


def test_roll_forward_takes_positions_from_qbo_and_aspire():
    from dkc_finance_mart.analytics.cash_recon_report import roll_forward

    recon, flow = _recon_with_positions()
    rolled, notes = roll_forward(recon, flow, aspire_ar=667_230.19)

    assert rolled.tab_name == "8.16.26"
    assert (rolled.cash_pcb, rolled.cash_wf) == (166_500.0, 3_000.0)
    assert rolled.ar_total == 667_230.19
    # The split has no system of record: Monthly carries, Non-Monthly absorbs.
    assert rolled.ar_monthly == flow.ar_monthly
    assert rolled.ar_non_monthly == pytest.approx(667_230.19 - flow.ar_monthly)
    cards = {c["name"]: c["balance"] for c in rolled.credit_cards}
    assert cards["Credit Card - AMEX Gold"] == 20_708.53
    assert cards["Credit Card - Chase Ink"] == 30_000.0          # carried, no QBO account
    assert "carried" in notes["Credit Card - Chase Ink"]
    wf_loc = rolled.credit_lines[0]
    assert (wf_loc["used"], wf_loc["available"]) == (87_558.19, pytest.approx(12_441.81))


def test_roll_forward_drops_started_weeks_and_renumbers():
    from dkc_finance_mart.analytics.cash_recon_report import roll_forward

    recon, flow = _recon_with_positions()
    rolled, _ = roll_forward(recon, flow)
    assert [w.week for w in rolled.weeks] == list(range(1, 8))
    assert rolled.weeks[0].start == "8/17/26"
    assert all(w.expected_surplus is None for w in rolled.weeks)


def test_roll_forward_without_aspire_carries_ar():
    from dkc_finance_mart.analytics.cash_recon_report import roll_forward

    recon, flow = _recon_with_positions()
    rolled, notes = roll_forward(recon, flow, aspire_ar=None)
    assert rolled.ar_total == flow.ar_total
    assert "unavailable" in notes["ar_non_monthly"]


def test_workbook_has_the_snapshot_tab_and_the_recon_tab(tmp_path):
    from openpyxl import load_workbook

    from dkc_finance_mart.analytics.cash_recon_report import default_filename, write_xlsx

    recon, flow = _recon_with_positions()
    assert default_filename(recon) == "CashFlow_Weekly_8.16.26.xlsx"
    book = load_workbook(write_xlsx(recon, tmp_path / "out.xlsx", flow=flow,
                                    aspire_ar=667_230.19))
    assert book.sheetnames == ["8.16.26", "Recon 8.16.26"]

    snapshot = book["8.16.26"]
    assert snapshot["A2"].value == "As of 8/16/2026"
    assert (snapshot["E6"].value, snapshot["G6"].value) == (166_500.0, 3_000.0)
    assert "QBO: Penn Community" in snapshot["E6"].comment.text
    assert snapshot["B22"].value.date() == dt.date(2026, 8, 17)

    recon_tab = book["Recon 8.16.26"]
    labels = {row[0].value: row for row in recon_tab.iter_rows() if row[0].value}
    assert recon_tab["C3"].value == "VARIANCE"
    assert labels["Missing in QBO"]
    assert labels["Receipts"][2].value == pytest.approx(64_750.0)   # forecast
    assert labels["Receipts"][3].value == 25_000.0                  # actual
    assert labels["Receipts"][4].value.startswith("=D")             # live variance
    assert "Bills Paid Week:" in labels and "Bank Roll (QBO)" in labels


def test_workbook_without_a_snapshot_still_writes_positions(tmp_path):
    from openpyxl import load_workbook

    from dkc_finance_mart.analytics.cash_recon_report import write_xlsx

    recon, _ = _recon_with_positions()
    book = load_workbook(write_xlsx(recon, tmp_path / "out.xlsx"))
    snapshot = book["8.16.26"]
    assert snapshot["E6"].value == 166_500.0
    assert snapshot["D17"].value == "=100000-C17"     # the source's own LOC limit
    assert "Forecast vs Actual" not in {c.value for c in book["Recon 8.16.26"]["A"]}


def test_undeposited_counts_recent_checks_and_cash_only():
    on_hand, stale = split_undeposited([
        {"PaymentType": "Check", "PaymentAmount": 400.0, "PaymentDate": "2026-09-22T00:00:00"},
        {"PaymentType": "Cash", "PaymentAmount": 4900.0, "PaymentDate": "2026-04-29T00:00:00"},
        {"PaymentType": "Credit Card", "PaymentAmount": 2286.16, "PaymentDate": "2026-09-17"},
        {"PaymentType": "Check", "PaymentAmount": 999.0, "PaymentDate": "2026-09-27"},  # after as-of
        {"PaymentType": "Check", "PaymentAmount": 50.0, "PaymentDate": "2026-09-20",
         "BankDepositID": 1470},
    ], as_of="2026-09-25")
    assert on_hand == 400.0
    assert [p["PaymentAmount"] for p in stale] == [4900.0]


def test_compare_to_snapshot_lines_up_every_header_input():
    from dkc_finance_mart.analytics.cash_recon_report import compare_to_snapshot, roll_forward

    recon, flow = _recon_with_positions()
    rolled, _ = roll_forward(recon, flow, aspire_ar=667_230.19)
    rows = {r["label"]: r for r in compare_to_snapshot(rolled, flow)}
    assert rows["  PCB"]["delta"] == pytest.approx(166_500.0 - flow.cash_pcb)
    assert rows["Credit Card - Chase Ink"]["delta"] == 0.0      # carried
    assert rows["  Undeposited"]["delta"] is None                # old layout: no such input
