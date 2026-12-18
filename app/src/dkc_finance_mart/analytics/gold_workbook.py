"""Export the gold views to one Excel workbook, one sheet per view.

For Excel on a Mac, where a live Athena ODBC connection needs a separate driver
and ODBC manager. Each sheet is a typed table (numbers, dates, booleans), with a
frozen header row and filters; build PivotTables on top of it. Re-run the
command to refresh.

    python -m dkc_finance_mart.cli gold-workbook                    # default sheets
    python -m dkc_finance_mart.cli gold-workbook --views gl_detail_recent,trial_balance_monthly
    python -m dkc_finance_mart.cli gold-workbook --env dev --out ~/Desktop/qbo.xlsx

Reads with your own AWS sign-in (`aws login --profile dkc`) through the
dkc-finance-<env> Athena workgroup; nothing is written to AWS except Athena's
own query results.
"""

from __future__ import annotations

import csv
import io
import time
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from ..pipeline.qbo.gold import REGION, Env, run_query

# Sheet order. gl_detail (all history, ~420k rows) is left out: it does not fit a
# worksheet comfortably; ask for it explicitly if needed (Excel's limit is 1,048,576).
DEFAULT_VIEWS = [
    "close_checklist_monthly",
    "tieout_summary_monthly",
    "trial_balance_monthly",
    "gl_detail_recent",
    "ar_open_items",
    "ap_open_items",
    "cash_activity",
    "over_under_monthly",
    "invoices",
    "bills",
    "payments",
    "deposits",
    "customers",
    "vendors",
    "accounts",
    "tb_tie_check",
    # Aspire-vs-QBO tie-outs (detail behind tieout_summary_monthly)
    "tieout_over_under_monthly",
    "tieout_ar_rollforward_monthly",
    "tieout_receipt_bill",
    "tieout_deposit",
    # month-end close (detail behind close_checklist_monthly)
    "close_inventory_holding_monthly",
    "close_exceptions",
]
EXCEL_MAX_ROWS = 1_048_575  # plus the header row


def _convert(value: str, athena_type: str):
    if value == "":
        return None
    t = athena_type.lower()
    try:
        if t in {"integer", "bigint", "smallint", "tinyint"}:
            return int(value)
        if t.startswith("decimal"):
            return Decimal(value)
        if t in {"double", "float", "real"}:
            return float(value)
        if t == "boolean":
            return value.lower() == "true"
        if t == "date":
            return date.fromisoformat(value)
        if t.startswith("timestamp"):
            return datetime.fromisoformat(value.replace(" UTC", "")[:26])
    except ValueError:
        return value
    return value


def fetch_view(env: Env, view: str, athena, s3) -> tuple[list[str], list[str], list[list]]:
    """(column names, athena types, typed rows) for one gold view."""
    qid = run_query(athena, f'SELECT * FROM {env.gold}."{view}"', env.workgroup)
    meta = athena.get_query_results(QueryExecutionId=qid, MaxResults=1)["ResultSet"]["ResultSetMetadata"]
    names = [c["Name"] for c in meta["ColumnInfo"]]
    types = [c["Type"] for c in meta["ColumnInfo"]]
    # The full result is a CSV in S3; much faster than paging GetQueryResults.
    location = athena.get_query_execution(QueryExecutionId=qid)["QueryExecution"]["ResultConfiguration"]["OutputLocation"]
    bucket, _, key = location[len("s3://"):].partition("/")
    body = s3.get_object(Bucket=bucket, Key=key)["Body"].read().decode("utf-8")
    reader = csv.reader(io.StringIO(body))
    next(reader, None)  # header
    rows = [[_convert(v, t) for v, t in zip(row, types, strict=False)] for row in reader]
    return names, types, rows


def _number_format(athena_type: str) -> str | None:
    t = athena_type.lower()
    if t.startswith("decimal"):
        return "#,##0.00;[Red]-#,##0.00"
    if t == "date":
        return "yyyy-mm-dd"
    if t.startswith("timestamp"):
        return "yyyy-mm-dd hh:mm"
    return None


def write_workbook(sheets: list[tuple[str, list[str], list[str], list[list]]], path: Path,
                   about: list[tuple[str, str]]) -> Path:
    from openpyxl import Workbook
    from openpyxl.styles import Font
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.table import Table, TableStyleInfo

    wb = Workbook()
    info = wb.active
    info.title = "About"
    for row in about:
        info.append(list(row))
    info.column_dimensions["A"].width = 24
    info.column_dimensions["B"].width = 90
    for cell in info["A"]:
        cell.font = Font(bold=True)

    for name, columns, types, rows in sheets:
        ws = wb.create_sheet(title=name[:31])
        ws.append(columns)
        for row in rows[:EXCEL_MAX_ROWS]:
            ws.append(row)
        for i, (col, t) in enumerate(zip(columns, types, strict=True), start=1):
            letter = get_column_letter(i)
            fmt = _number_format(t)
            if fmt:
                for cell in ws[letter][1:]:
                    cell.number_format = fmt
            ws.column_dimensions[letter].width = max(10, min(40, len(col) + 2))
        ws.freeze_panes = "A2"
        if rows:
            ref = f"A1:{get_column_letter(len(columns))}{min(len(rows), EXCEL_MAX_ROWS) + 1}"
            table = Table(displayName=f"t_{name}"[:250], ref=ref)
            table.tableStyleInfo = TableStyleInfo(name="TableStyleLight9", showRowStripes=True)
            ws.add_table(table)
    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)
    return path


def run(env_name: str = "prod", views: list[str] | None = None, out: Path | None = None,
        athena=None, s3=None) -> tuple[Path, list[tuple[str, int]]]:
    env = Env.of(env_name)
    if athena is None or s3 is None:
        import boto3

        athena = athena or boto3.client("athena", region_name=REGION)
        s3 = s3 or boto3.client("s3", region_name=REGION)
    views = views or DEFAULT_VIEWS
    started = time.time()
    sheets, counts = [], []
    for view in views:
        names, types, rows = fetch_view(env, view, athena, s3)
        if len(rows) > EXCEL_MAX_ROWS:
            print(f"  {view}: {len(rows):,} rows, truncated to Excel's limit of {EXCEL_MAX_ROWS:,}")
        sheets.append((view, names, types, rows))
        counts.append((view, len(rows)))
        print(f"  {view:24} {len(rows):>9,} rows")
    if out is None:
        from ..connectors.config import APP_ROOT

        out = APP_ROOT / "out" / f"QBO_Mart_{env_name}_{date.today().isoformat()}.xlsx"
    about = [
        ("Source", f"Athena {env.workgroup}, database {env.gold} (QuickBooks Online via the Glue pipeline)"),
        ("Generated", datetime.now().strftime("%Y-%m-%d %H:%M")),
        ("Refresh", "Re-run: python -m dkc_finance_mart.cli gold-workbook"),
        ("Sign", "debit/credit are positive; net_amount and balance = debit - credit"),
        ("Summing reports", "trial_balance_monthly.balance is the closing balance as QBO's TrialBalance shows it"),
        ("tb_tie_check", "Empty = the mart ties to QBO's TrialBalance to the cent"),
        ("tieout_*", "Aspire vs QBO: summary by month, then over/under, A/R, receipts vs bills, deposits"),
        ("Fetch time", f"{time.time() - started:.0f} s"),
    ] + [(f"sheet: {v}", f"{n:,} rows") for v, n in counts]
    return write_workbook(sheets, Path(out).expanduser(), about), counts
