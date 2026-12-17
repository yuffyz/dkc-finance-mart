from datetime import date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from dkc_finance_mart.connectors.config import ConfigError
from dkc_finance_mart.pipeline.qbo import reports as R

# Synthetic report trees in the shapes QBO returned on 2026-12-16 (no real data).

BALANCE_SHEET = {
    "Header": {"ReportName": "BalanceSheet", "StartPeriod": "2026-12-15", "EndPeriod": "2026-12-15",
               "ReportBasis": "Accrual", "Time": "2026-12-16T04:01:02-08:00",
               "Option": [{"Name": "NoReportData", "Value": "false"}]},
    "Columns": {"Column": [
        {"ColTitle": "", "ColType": "Account", "MetaData": [{"Name": "ColKey", "Value": "account"}]},
        {"ColTitle": "Total", "ColType": "Money", "MetaData": [{"Name": "ColKey", "Value": "total"}]},
    ]},
    "Rows": {"Row": [
        {"type": "Section", "group": "TotalAssets",
         "Header": {"ColData": [{"value": "ASSETS"}, {"value": ""}]},
         "Rows": {"Row": [
             {"type": "Data", "ColData": [{"value": "Checking", "id": "10"}, {"value": "100.00"}]},
             # Parent account with its own balance AND a sub-account: the header carries an amount.
             {"type": "Section",
              "Header": {"ColData": [{"value": "Accounts Receivable", "id": "90"}, {"value": "250.00"}]},
              "Rows": {"Row": [
                  {"type": "Data", "ColData": [{"value": "Allowance", "id": "91"}, {"value": "(50.00)"}]},
              ]},
              "Summary": {"ColData": [{"value": "Total Accounts Receivable"}, {"value": "200.00"}]}},
         ]},
         "Summary": {"ColData": [{"value": "TOTAL ASSETS"}, {"value": "300.00"}]}},
        {"type": "Section", "group": "TotalLiabilitiesAndEquity",
         "Header": {"ColData": [{"value": "LIABILITIES AND EQUITY"}, {"value": ""}]},
         "Rows": {"Row": [
             {"type": "Data", "ColData": [{"value": "Retained Earnings", "id": "50"}, {"value": "300.00"}]},
         ]},
         "Summary": {"ColData": [{"value": "TOTAL LIABILITIES AND EQUITY"}, {"value": "300.00"}]}},
    ]},
}

TRIAL_BALANCE = {
    "Header": {"ReportName": "TrialBalance", "StartPeriod": "2026-01-01", "EndPeriod": "2026-12-15",
               "ReportBasis": "Accrual", "Option": [{"Name": "NoReportData", "Value": "false"}]},
    # No ColKey and a blank first title, as QBO sends for TrialBalance.
    "Columns": {"Column": [
        {"ColTitle": "", "ColType": "Account"},
        {"ColTitle": "Debit", "ColType": "Money"},
        {"ColTitle": "Credit", "ColType": "Money"},
    ]},
    "Rows": {"Row": [
        {"ColData": [{"value": "Checking", "id": "10"}, {"value": "1,000.00"}, {"value": ""}]},
        {"ColData": [{"value": "Revenue", "id": "40"}, {"value": ""}, {"value": "1000.00"}]},
        {"type": "Section", "group": "GrandTotal",
         "Summary": {"ColData": [{"value": "TOTAL"}, {"value": "1000.00"}, {"value": "1000.00"}]}},
    ]},
}

GENERAL_LEDGER = {
    "Header": {"ReportName": "GeneralLedger", "StartPeriod": "2026-12-01", "EndPeriod": "2026-12-15",
               "Option": [{"Name": "NoReportData", "Value": "false"}]},
    "Columns": {"Column": [
        {"ColTitle": "Date", "ColType": "Date", "MetaData": [{"Name": "ColKey", "Value": "tx_date"}]},
        {"ColTitle": "Transaction Type", "ColType": "String", "MetaData": [{"Name": "ColKey", "Value": "txn_type"}]},
        {"ColTitle": "Amount", "ColType": "Money", "MetaData": [{"Name": "ColKey", "Value": "subt_nat_amount"}]},
    ]},
    "Rows": {"Row": [
        {"type": "Section", "Header": {"ColData": [{"value": "Checking", "id": "10"}, {"value": ""}, {"value": ""}]},
         "Rows": {"Row": [
             {"type": "Data", "ColData": [{"value": "Beginning Balance"}, {"value": ""}, {"value": ""}]},
             {"type": "Data", "ColData": [{"value": "2026-12-01"}, {"value": "Deposit", "id": "777"},
                                          {"value": "-51.35"}]},
         ]},
         "Summary": {"ColData": [{"value": "Total for Checking"}, {"value": ""}, {"value": "-51.35"}]}},
    ]},
}


# -- config and dates -------------------------------------------------------------------


def test_repo_config_loads_and_every_report_plans():
    config = R.load_reports_config()
    assert config.fiscal_year_start_month == 1
    names = {r.name for r in R.select_reports(config, [])}
    assert names == {"TrialBalance", "BalanceSheet", "ProfitAndLoss", "AgedReceivableDetail",
                     "AgedPayableDetail", "CustomerBalance", "GeneralLedger"}
    for spec in config.reports.values():
        assert spec.table.startswith("rpt_")
        for req in R.plan_requests(spec, date(2026, 12, 15)):
            assert not any(v in R.DATE_TOKENS for v in req.params.values())


def test_aging_reports_do_not_get_accounting_method():
    config = R.load_reports_config()
    (req,) = R.plan_requests(config.reports["AgedReceivableDetail"], date(2026, 12, 15))
    assert req.params == {"report_date": "2026-12-15"}
    (tb,) = R.plan_requests(config.reports["TrialBalance"], date(2026, 12, 15))
    assert tb.params == {"accounting_method": "Accrual", "start_date": "2026-01-01", "end_date": "2026-12-15"}


@pytest.mark.parametrize("as_of, fy, expected", [
    (date(2026, 12, 15), 1, {"month_start": date(2026, 12, 1), "fy_start": date(2026, 1, 1),
                              "prior_month_start": date(2026, 11, 1), "prior_month_end": date(2026, 11, 30)}),
    # First of January: the month and the fiscal year both start that day; prior month is last December.
    (date(2027, 1, 1), 1, {"month_start": date(2027, 1, 1), "fy_start": date(2027, 1, 1),
                            "prior_month_start": date(2026, 12, 1), "prior_month_end": date(2026, 12, 31)}),
    (date(2028, 3, 10), 1, {"prior_month_end": date(2028, 2, 29)}),       # leap year
    (date(2026, 3, 5), 7, {"fy_start": date(2025, 7, 1)}),                # July fiscal year
    (date(2026, 7, 1), 7, {"fy_start": date(2026, 7, 1)}),
])
def test_date_tokens(as_of, fy, expected):
    tokens = R.date_tokens(as_of, fy)
    assert tokens["as_of"] == as_of
    for key, value in expected.items():
        assert tokens[key] == value


def test_default_as_of_is_yesterday_in_new_york():
    # 03:00 UTC on Dec 16 is still Dec 15 in New York, so "yesterday" is Dec 14.
    now = datetime(2026, 12, 16, 3, 0, tzinfo=ZoneInfo("UTC"))
    assert R.default_as_of("America/New_York", now) == date(2026, 12, 14)
    assert R.default_as_of("America/New_York", datetime(2026, 12, 16, 7, 0, tzinfo=ZoneInfo("America/New_York"))) \
        == date(2026, 12, 15)


def test_config_rejects_bad_date_token(tmp_path):
    path = tmp_path / "r.yml"
    path.write_text("reports:\n  BalanceSheet:\n    variants:\n      x: {end_date: tomorrow}\n")
    with pytest.raises(ConfigError, match="tomorrow"):
        R.load_reports_config(path)


def test_select_rejects_unknown_and_disabled(tmp_path):
    path = tmp_path / "r.yml"
    path.write_text("reports:\n  A: {variants: {x: {report_date: as_of}}}\n"
                    "  B: {enabled: false, variants: {x: {report_date: as_of}}}\n")
    config = R.load_reports_config(path)
    assert [r.name for r in R.select_reports(config, [])] == ["A"]
    with pytest.raises(ConfigError, match="Unknown"):
        R.select_reports(config, ["Nope"])
    with pytest.raises(ConfigError, match="disabled"):
        R.select_reports(config, ["B"])


# -- flattening -----------------------------------------------------------------------


def test_snake():
    assert R.snake("AgedReceivableDetail") == "aged_receivable_detail"
    assert R.snake("Open Balance") == "open_balance"
    assert R.snake("1 - 30") == "1_30"


def test_columns_fall_back_to_title_then_type_and_avoid_reserved():
    cols = R.report_columns(TRIAL_BALANCE)
    assert [(c.key, c.spark_type) for c in cols] == [
        ("account", "string"), ("debit", "decimal(18,2)"), ("credit", "decimal(18,2)")]
    clash = {"Columns": {"Column": [{"ColTitle": "Label", "ColType": "String"},
                                    {"ColTitle": "1 - 30", "ColType": "Money"},
                                    {"ColTitle": "", "ColType": ""}]}}
    assert [c.key for c in R.report_columns(clash)] == ["label_col", "c_1_30", "col_2"]


def test_balance_sheet_paths_summaries_and_header_amounts():
    flat = R.flatten_report(BALANCE_SHEET)
    got = [(r["row_type"], r["depth"], r["section_path"], r["label"], r["account_id"], r["total"]) for r in flat.rows]
    assert got == [
        ("Data", 1, "ASSETS", "Checking", "10", Decimal("100.00")),
        ("Header", 1, "ASSETS", "Accounts Receivable", "90", Decimal("250.00")),
        ("Data", 2, "ASSETS > Accounts Receivable", "Allowance", "91", Decimal("-50.00")),
        ("Summary", 1, "ASSETS > Accounts Receivable", "Total Accounts Receivable", None, Decimal("200.00")),
        ("Summary", 0, "ASSETS", "TOTAL ASSETS", None, Decimal("300.00")),
        ("Data", 1, "LIABILITIES AND EQUITY", "Retained Earnings", "50", Decimal("300.00")),
        ("Summary", 0, "LIABILITIES AND EQUITY", "TOTAL LIABILITIES AND EQUITY", None, Decimal("300.00")),
    ]
    assert [r["row_seq"] for r in flat.rows] == list(range(1, 8))
    assert flat.rows[2]["section_id"] == "90"
    assert flat.rows[4]["row_group"] == "TotalAssets"
    assert flat.schema == [("account", "string"), ("account_id", "string"), ("total", "decimal(18,2)")]
    # Leaves + parent header amounts = total assets: nothing double counted or lost.
    assets = [r for r in flat.rows if r["section_path"].startswith("ASSETS") and r["row_type"] != "Summary"]
    assert sum(r["total"] for r in assets) == Decimal("300.00")
    assert R.check_report("BalanceSheet", flat) == []


def test_general_ledger_ids_dates_and_beginning_balance():
    flat = R.flatten_report(GENERAL_LEDGER)
    beginning, deposit, total = flat.rows
    assert beginning["label"] == "Beginning Balance" and beginning["tx_date"] is None
    assert deposit["tx_date"] == date(2026, 12, 1)
    assert deposit["txn_type"] == "Deposit" and deposit["txn_type_id"] == "777"
    assert deposit["section"] == "Checking" and deposit["section_id"] == "10"
    assert deposit["subt_nat_amount"] == Decimal("-51.35")
    assert beginning["txn_type_id"] is None          # id columns exist on every row
    assert total["row_type"] == "Summary"
    assert flat.id_columns == ["txn_type"]


def test_snapshot_rows_follow_table_column_order():
    flat = R.flatten_report(TRIAL_BALANCE)
    schema = R.merged_schema([flat]) + [("extra_from_older_run", "string")]
    columns = [c for c, _ in schema]
    rows = R.snapshot_rows(flat, snapshot_date=date(2026, 12, 15), variant="ytd", run_id="r1",
                           table_columns=columns)
    first = dict(zip(columns, rows[0], strict=True))
    assert first["snapshot_date"] == date(2026, 12, 15)
    assert first["start_date"] == date(2026, 1, 1) and first["end_date"] == date(2026, 12, 15)
    assert first["report_basis"] == "Accrual" and first["variant"] == "ytd" and first["run_id"] == "r1"
    assert first["account"] == "Checking" and first["debit"] == Decimal("1000.00") and first["credit"] is None
    assert first["extra_from_older_run"] is None
    assert columns[:2] == ["snapshot_date", "variant"] and columns[-3:-1] == ["run_id", "report_time"]


def test_merged_schema_unions_variants():
    a = R.flatten_report(GENERAL_LEDGER)
    b = R.flatten_report({**GENERAL_LEDGER, "Columns": {"Column": GENERAL_LEDGER["Columns"]["Column"] + [
        {"ColTitle": "Memo", "ColType": "String", "MetaData": [{"Name": "ColKey", "Value": "memo"}]}]}})
    names = [c for c, _ in R.merged_schema([a, b])]
    assert names.count("tx_date") == 1 and "memo" in names and "txn_type_id" in names


# -- checks ---------------------------------------------------------------------------


def test_trial_balance_checks():
    assert R.check_report("TrialBalance", R.flatten_report(TRIAL_BALANCE)) == []
    unbalanced = {**TRIAL_BALANCE, "Rows": {"Row": TRIAL_BALANCE["Rows"]["Row"][:2] + [
        {"type": "Section", "group": "GrandTotal",
         "Summary": {"ColData": [{"value": "TOTAL"}, {"value": "1000.00"}, {"value": "999.00"}]}}]}}
    problems = R.check_report("TrialBalance", R.flatten_report(unbalanced))
    assert any("debits 1000.00 != credits 999.00" in p for p in problems)
    assert any("credit" in p and "TOTAL row" in p for p in problems)


def test_balance_sheet_check_catches_imbalance():
    bad = {**BALANCE_SHEET, "Rows": {"Row": [BALANCE_SHEET["Rows"]["Row"][0], {
        **BALANCE_SHEET["Rows"]["Row"][1],
        "Summary": {"ColData": [{"value": "TOTAL LIABILITIES AND EQUITY"}, {"value": "299.00"}]}}]}}
    assert R.check_report("BalanceSheet", R.flatten_report(bad)) == [
        "BalanceSheet: assets 300.00 != liabilities and equity 299.00"]


def test_empty_report_ok_only_when_qbo_says_no_data():
    empty = {"Header": {"Option": [{"Name": "NoReportData", "Value": "true"}]}, "Columns": {"Column": []}, "Rows": {}}
    assert R.check_report("AgedPayableDetail", R.flatten_report(empty)) == []
    silent = {"Header": {"Option": [{"Name": "NoReportData", "Value": "false"}]}, "Columns": {"Column": []}, "Rows": {}}
    assert R.check_report("AgedPayableDetail", R.flatten_report(silent)) != []


def test_bronze_key():
    assert R.bronze_key("BalanceSheet", date(2026, 12, 15), "as_of") == \
        "bronze/qbo/_reports/BalanceSheet/snapshot_date=2026-12-15/as_of.json.gz"
