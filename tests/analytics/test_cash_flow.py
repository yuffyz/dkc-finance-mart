"""Weekly cash-flow forecast arithmetic. No network, no credentials.

Figures are the real 2026-08-11 snapshot from
/Main/Finance_Accounting/Cash_Flow/CashFlow_Weekly_8.11.26.xlsx, so a regression
here means the generator stopped reproducing a document that was checked by hand.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from dkc_finance_mart.analytics.cash_flow import (
    Bill,
    CashFlow,
    Week,
    compare_actuals,
    format_report,
    load,
    write_xlsx,
)

PARAMS = "analytics/cashflow/2026-08-11.yml"

# The eight weeks as the workbook states them: bills, pct, monthly, surplus.
EXPECTED = [
    (1, 78500, 0.05, 50000, 78250),
    (2, 145400, 0.10, 75000, 37350),
    (3, 207000, 0.15, 75000, -50400),
    (4, 195500, 0.15, 50000, -151650),
    (5, 181000, 0.10, 100000, -203150),
    (6, 178000, 0.15, 50000, -286900),
    (7, 209000, 0.15, 75000, -376650),
    (8, 215500, 0.15, 50000, -497900),
]


@pytest.fixture
def flow() -> CashFlow:
    return load(PARAMS)


# -- the source document reconciles ----------------------------------------


def test_verify_finds_no_discrepancies(flow):
    assert flow.verify() == []


def test_every_week_reproduces_the_workbook(flow):
    rows = flow.schedule()
    assert len(rows) == 8
    for row, (week, bills, pct, monthly, surplus) in zip(rows, EXPECTED):
        assert row["week"] == week
        assert row["total_bills"] == pytest.approx(bills, abs=0.5)
        assert row["pct_ar"] == pytest.approx(pct, abs=1e-9)
        assert row["assumed_monthly"] == pytest.approx(monthly, abs=0.5)
        assert row["surplus"] == pytest.approx(surplus, abs=0.5)


def test_header_figures(flow):
    assert (flow.ar_total, flow.ar_monthly, flow.ar_non_monthly) == (685000, 295000, 390000)
    assert (flow.cash_total, flow.cash_pcb, flow.cash_wf) == (92000, 79000, 13000)
    assert flow.total_credit_cards == 157500
    assert flow.pct_schedule_total == 1.0


# -- the arithmetic --------------------------------------------------------


def test_assumed_checks_uses_monthly_ar_not_total_ar(flow):
    """5% -> 14,750 against monthly A/R of 295,000. Against total A/R of 685,000
    it would be 34,250, which appears nowhere in the workbook."""
    week = next(w for w in flow.weeks if w.week == 1)
    assert flow.assumed_checks(week) == pytest.approx(14750, abs=0.5)
    assert flow.assumed_checks(week) != pytest.approx(0.05 * flow.ar_total, abs=0.5)


def test_surplus_is_a_running_balance_from_the_cash_position(flow):
    rows = flow.schedule()
    first = rows[0]
    assert first["surplus"] == pytest.approx(
        flow.cash_total + first["assumed_checks"]
        + first["assumed_monthly"] - first["total_bills"], abs=0.5)
    for prior, row in zip(rows, rows[1:]):
        assert row["surplus"] == pytest.approx(
            prior["surplus"] + row["assumed_checks"]
            + row["assumed_monthly"] - row["total_bills"], abs=0.5)


def test_cumulative_pct_reaches_exactly_one(flow):
    assert flow.schedule()[-1]["cum_pct_ar"] == pytest.approx(1.0, abs=1e-9)


# -- verify() actually catches things --------------------------------------


def _minimal(**over) -> CashFlow:
    base = dict(
        as_of="2026-08-11", title="DKC Landscaping", tab_name="8.11.26",
        ar_total=100.0, ar_monthly=60.0, ar_non_monthly=40.0,
        cash_total=10.0, cash_pcb=6.0, cash_wf=4.0, cash_note="",
        credit_cards=[], credit_lines=[],
        weeks=[Week(1, "8/10/26", "8/16/26", [Bill("X", 5.0)], 1.0, 0.0)],
    )
    base.update(over)
    return CashFlow(**base)


def test_verify_flags_an_ar_split_that_does_not_foot():
    flow = _minimal(ar_non_monthly=39.0)
    assert any("A/R split does not foot" in p for p in flow.verify())


def test_verify_flags_a_cash_split_that_does_not_foot():
    flow = _minimal(cash_wf=3.0)
    assert any("Cash split does not foot" in p for p in flow.verify())


def test_verify_flags_a_collection_schedule_that_is_not_100_percent():
    flow = _minimal(weeks=[Week(1, "a", "b", [], 0.5, 0.0)])
    assert any("not 100%" in p for p in flow.verify())


def test_verify_flags_a_surplus_that_disagrees_with_the_file():
    """This is what caught a real extraction bug: two Future Payments rows were
    swept into week 8's bills, overstating them by exactly 37,000."""
    flow = _minimal(weeks=[Week(1, "a", "b", [Bill("X", 5.0)], 1.0, 0.0,
                                expected_surplus=999.0)])
    problems = flow.verify()
    assert any("computed surplus" in p for p in problems)


def test_verify_ignores_weeks_with_no_expected_figure():
    assert _minimal().verify() == []


# -- rendering -------------------------------------------------------------


def test_report_uses_the_workbook_row_labels(flow):
    text = format_report(flow)
    for label in ("AR Balance", "Cash Position", "Total Credit Cards",
                  "Bills to Pay Week:", "% AR\tCum % AR\tMonthly",
                  "Assumed received Checks", "Assumed received Monthly",
                  "Cash Surplus (Shortage)", "Future Payments"):
        assert label in text


def test_negatives_render_in_parentheses_and_zero_as_dash(flow):
    text = format_report(flow)
    assert "(497,900)" in text        # the workbook's own convention
    assert "- 0" in text              # zero balances, e.g. Quicksilver


def evaluate(sheet, ref: str) -> float:
    """Evaluate one cell of a generated sheet, following its formulas.

    Covers exactly the shapes the writer emits: + - * over cell references and
    numbers, and SUM over a single-column range. Enough to prove the workbook
    computes the source figures in Excel without needing Excel.
    """
    import re

    value = sheet[ref].value
    if not isinstance(value, str) or not value.startswith("="):
        return float(value or 0)
    expr = value[1:].replace("$", "")

    def total(match):
        col, first, last = match.group(1), int(match.group(2)), int(match.group(4))
        return repr(sum(evaluate(sheet, f"{col}{r}") for r in range(first, last + 1)))

    expr = re.sub(r"SUM\(([A-Z])(\d+):([A-Z])(\d+)\)", total, expr)
    expr = re.sub(r"\b([A-Z]\d+)\b", lambda m: repr(evaluate(sheet, m.group(1))), expr)
    assert re.fullmatch(r"[0-9.+\-* ()e]+", expr), expr
    return eval(expr)  # noqa: S307 - digits and operators only, asserted above


def _written(flow, tmp_path):
    from openpyxl import load_workbook

    return load_workbook(write_xlsx(flow, tmp_path / "cf.xlsx"))[flow.tab_name]


def test_xlsx_labels_are_in_column_a_with_formulas_behind_them(flow, tmp_path):
    sheet = _written(flow, tmp_path)
    assert (sheet["A5"].value, sheet["C5"].value) == ("AR Balance", "=+E5+G5")
    assert (sheet["A15"].value, sheet["C15"].value) == ("Total Credit Cards", "=SUM(C7:C14)")
    assert sheet["C33"].value == "=$E$5*D33"          # checks on MONTHLY A/R
    assert sheet["C35"].value == "=C6-C31+C33+C34"    # week 1 opens on cash position
    assert sheet["C48"].value == "=C35-C44+C46+C47"   # later weeks chain


def test_xlsx_formulas_reproduce_every_weeks_surplus(flow, tmp_path):
    sheet = _written(flow, tmp_path)
    assert evaluate(sheet, "C5") == 685000
    assert evaluate(sheet, "C6") == 92000
    assert evaluate(sheet, "C15") == 157500
    surpluses = [evaluate(sheet, f"C{row[0].row}") for row in sheet.iter_rows()
                 if row[0].value == "Cash Surplus (Shortage)"]
    assert surpluses == pytest.approx([w[4] for w in EXPECTED], abs=0.5)


def test_xlsx_inputs_are_blue_and_formulas_are_not(flow, tmp_path):
    from dkc_finance_mart.analytics.cash_flow import INPUT_BLUE

    sheet = _written(flow, tmp_path)
    assert sheet["E5"].font.color.rgb == INPUT_BLUE     # typed monthly A/R
    assert sheet["C23"].font.color.rgb == INPUT_BLUE    # a bill
    assert sheet["C31"].font.color is None or sheet["C31"].font.color.rgb != INPUT_BLUE


def test_xlsx_sheet_name_is_the_tab_name(flow, tmp_path):
    from openpyxl import load_workbook

    path = write_xlsx(flow, tmp_path / "cf.xlsx")
    assert load_workbook(path).sheetnames == ["8.11.26"]


SOURCE_WORKBOOK = (Path(__file__).resolve().parents[4]
                   / "DKC/finance/cash_flow/CashFlow_Weekly_8.11.26.xlsx")


@pytest.mark.skipif(not SOURCE_WORKBOOK.exists(), reason="source workbook not on this machine")
def test_xlsx_matches_the_source_workbook_cell_for_cell(flow, tmp_path):
    """Value or formula, number format, bold, font colour and underline of every
    non-blank cell, against the hand-maintained 8.11.26 tab."""
    from openpyxl import load_workbook

    source = load_workbook(SOURCE_WORKBOOK)["8.11.26"]
    ours = _written(flow, tmp_path)

    def signature(cell):
        value = cell.value
        if value is None or (isinstance(value, str) and not value.strip()):
            return None   # the source has stray whitespace-only cells
        color = cell.font.color
        rgb = color.rgb if color is not None and color.type == "rgb" else None
        return (value, cell.number_format, bool(cell.font.b), rgb, cell.border.bottom.style)

    rows = max(source.max_row, ours.max_row)
    mismatches = [
        f"{col}{r}: source {signature(source[f'{col}{r}'])} ours {signature(ours[f'{col}{r}'])}"
        for r in range(1, rows + 1) for col in "ABCDEFGHIJK"
        if signature(source[f"{col}{r}"]) != signature(ours[f"{col}{r}"])
    ]
    assert mismatches == []
    for col in "ABCDEF":
        assert ours.column_dimensions[col].width == pytest.approx(
            source.column_dimensions[col].width)


# -- actuals comparison ----------------------------------------------------


def test_compare_actuals_reports_deltas_and_missing_accounts(flow):
    balances = {
        "Penn Community": 154965.16,
        "Wells Fargo Checking-8896": 9474.53,
        "American Express Gold": 20708.53,
    }
    rows = {r["label"]: r for r in compare_actuals(flow, balances, aspire_ar=667230.19)}

    assert rows["cash_pcb"]["delta"] == pytest.approx(79000 - 154965.16, abs=0.01)
    assert rows["AR Balance"]["delta"] == pytest.approx(685000 - 667230.19, abs=0.01)

    # Chase Ink has no counterpart in the chart of accounts and must say so
    # rather than silently comparing against zero.
    ink = rows["Credit Card - Chase Ink"]
    assert ink["qbo_account"] is None
    assert ink["derived"] is None
    assert ink["delta"] is None


def test_compare_actuals_tolerates_an_unavailable_aspire(flow):
    rows = {r["label"]: r for r in compare_actuals(flow, {}, aspire_ar=None)}
    assert rows["AR Balance"]["derived"] is None
    assert rows["AR Balance"]["delta"] is None


# -- params file integrity -------------------------------------------------


def test_params_future_payments_are_not_also_bills():
    """Future Payments must not appear in any week's bills — that double count
    was the 37,000 error verify() caught."""
    doc = yaml.safe_load(open(PARAMS))
    future = {f["name"] for f in doc["future_payments"]}
    for week in doc["weeks"]:
        overlap = {b["name"] for b in week["bills"]} & future
        assert not overlap, f"week {week['week']} double-counts {overlap}"


# -- workbook import -------------------------------------------------------

LATEST_WORKBOOK = SOURCE_WORKBOOK.with_name("CashFlow_Weekly_9.25.26.xlsx")


@pytest.mark.skipif(not SOURCE_WORKBOOK.exists(), reason="source workbook not on this machine")
def test_importing_the_8_11_tab_reproduces_the_hand_written_snapshot(flow):
    from dkc_finance_mart.analytics.cash_flow import load_xlsx

    imported = load_xlsx(SOURCE_WORKBOOK, "8.11.26")
    assert imported.verify() == []
    assert imported.cash_undeposited is None           # pre-Undeposited layout
    for field_name in ("as_of", "tab_name", "ar_total", "ar_monthly", "cash_total",
                       "cash_note", "credit_cards", "credit_lines", "future_payments"):
        assert getattr(imported, field_name) == getattr(flow, field_name), field_name
    assert imported.schedule() == flow.schedule()


@pytest.mark.skipif(not LATEST_WORKBOOK.exists(), reason="9.25.26 workbook not on this machine")
def test_importing_the_undeposited_layout_verifies_against_excels_own_figures():
    from dkc_finance_mart.analytics.cash_flow import load_xlsx

    imported = load_xlsx(LATEST_WORKBOOK, "9.25.26")
    assert imported.cash_undeposited == 0.0
    assert (imported.cash_pcb, imported.cash_wf, imported.cash_total) == (165_000, 16_500, 181_500)
    assert len(imported.weeks) == 8
    assert imported.verify() == []     # every week's surplus matches Excel's cached value


@pytest.mark.skipif(not LATEST_WORKBOOK.exists(), reason="9.25.26 workbook not on this machine")
def test_import_then_write_round_trips_the_9_25_tab_cell_for_cell(tmp_path):
    from openpyxl import load_workbook

    from dkc_finance_mart.analytics.cash_flow import load_xlsx

    ours = load_workbook(write_xlsx(load_xlsx(LATEST_WORKBOOK, "9.25.26"),
                                    tmp_path / "rt.xlsx"))["9.25.26"]
    source = load_workbook(LATEST_WORKBOOK)["9.25.26"]

    def signature(cell):
        value = cell.value
        if value is None or (isinstance(value, str) and not value.strip()):
            return None
        color = cell.font.color
        rgb = color.rgb if color is not None and color.type == "rgb" else None
        return (value, cell.number_format, bool(cell.font.b), rgb, cell.border.bottom.style)

    mismatches = [f"{col}{r}" for r in range(1, max(source.max_row, ours.max_row) + 1)
                  for col in "ABCDEFGHIJK"
                  if signature(source[f"{col}{r}"]) != signature(ours[f"{col}{r}"])]
    assert mismatches == []


def test_dump_then_load_round_trips(flow, tmp_path):
    from dkc_finance_mart.analytics.cash_flow import dump

    again = load(dump(flow, tmp_path / "s.yml"))
    assert again.schedule() == flow.schedule()
    assert again.credit_cards == flow.credit_cards and again.cash_note == flow.cash_note
