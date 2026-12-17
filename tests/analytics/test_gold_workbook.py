from datetime import date, datetime
from decimal import Decimal

from openpyxl import load_workbook

from dkc_finance_mart.analytics import gold_workbook as gw
from dkc_finance_mart.pipeline.qbo.gold import Env


def test_convert_types():
    assert gw._convert("", "varchar") is None
    assert gw._convert("12", "bigint") == 12
    assert gw._convert("-51.35", "decimal(18,2)") == Decimal("-51.35")
    assert gw._convert("true", "boolean") is True
    assert gw._convert("2026-12-15", "date") == date(2026, 12, 15)
    assert gw._convert("2026-12-16 12:41:21.148", "timestamp(3)") == datetime(2026, 12, 16, 12, 41, 21, 148000)
    assert gw._convert("not a date", "date") == "not a date"
    assert gw._convert("Penn Community", "varchar") == "Penn Community"


class FakeAthena:
    def start_query_execution(self, QueryString, WorkGroup):
        assert WorkGroup == "dkc-finance-prod" and 'qbo_gold."accounts"' in QueryString
        return {"QueryExecutionId": "q1"}

    def get_query_execution(self, QueryExecutionId):
        return {"QueryExecution": {"Status": {"State": "SUCCEEDED"},
                                   "ResultConfiguration": {"OutputLocation": "s3://lake/athena-results/q1.csv"}}}

    def get_query_results(self, QueryExecutionId, MaxResults):
        return {"ResultSet": {"ResultSetMetadata": {"ColumnInfo": [
            {"Name": "account_id", "Type": "varchar"}, {"Name": "current_balance", "Type": "decimal(18,2)"},
            {"Name": "updated", "Type": "date"}]}}}


class FakeS3:
    def get_object(self, Bucket, Key):
        assert (Bucket, Key) == ("lake", "athena-results/q1.csv")

        class Body:
            def read(self):
                return b'"account_id","current_balance","updated"\n"90","-319552.63","2026-12-15"\n"30","",""\n'
        return {"Body": Body()}


def test_run_writes_typed_table(tmp_path):
    out = tmp_path / "mart.xlsx"
    path, counts = gw.run("prod", ["accounts"], out, athena=FakeAthena(), s3=FakeS3())
    assert counts == [("accounts", 2)]
    wb = load_workbook(path)
    assert wb.sheetnames == ["About", "accounts"]
    ws = wb["accounts"]
    assert [c.value for c in ws[1]] == ["account_id", "current_balance", "updated"]
    assert ws["B2"].value == -319552.63 and ws["B2"].number_format.startswith("#,##0.00")
    assert ws["C2"].value == datetime(2026, 12, 15)
    assert ws["B3"].value is None
    assert ws.freeze_panes == "A2" and "t_accounts" in ws.tables


def test_fetch_quotes_view_name():
    names, types, rows = gw.fetch_view(Env.of("prod"), "accounts", FakeAthena(), FakeS3())
    assert names == ["account_id", "current_balance", "updated"] and len(rows) == 2
