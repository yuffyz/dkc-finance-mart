"""QBO report snapshots: config, request dates, flattening, tie-out checks.

Reports are not entities. They have no Id, no LastUpdatedTime and no CDC; each
call returns a computed tree for one set of dates. So they are stored as
snapshots: every daily run asks for each report "as of yesterday" and writes
the rows under that `snapshot_date`, replacing any earlier run for the same
date. History accumulates one snapshot per day.

Pure Python, no Spark, no network, so all of it is unit-tested. The Glue job
(pipeline/qbo/glue/jobs/qbo_reports.py) does the IO.

Row model (one silver table per report, `rpt_<report>`):

  snapshot_date, variant, start_date, end_date, report_basis   which request
  row_seq, depth, row_type, row_group                          where in the tree
  section_path, section, section_id                            enclosing headers
  label, label_id                                              first cell, raw
  <one column per report column>  typed: Money -> decimal(18,2), Date -> date
  <column>_id                     the QBO id carried by that cell, if any
  run_id, report_time                                          audit

`row_type` is Data for detail rows and Summary for section totals ("Total
Current Assets", "TOTAL"); Header only when a section header itself carries
amounts (not seen in DKC's reports so far). Excel users filter on
row_type <> 'Summary' to avoid double counting, and use Summary rows to read a
total directly.
"""

from __future__ import annotations

import re
from calendar import monthrange
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import yaml

from ...connectors.config import REPO_ROOT, ConfigError
from .flatten import _CENT, MONEY, to_date, to_decimal, to_timestamp

DEFAULT_REPORTS_FILE = REPO_ROOT / "pipeline" / "qbo" / "config" / "qbo_reports.yml"

# Date tokens a variant may use for any date parameter.
DATE_TOKENS = {"as_of", "month_start", "fy_start", "prior_month_start", "prior_month_end"}

META_COLUMNS: list[tuple[str, str]] = [
    ("snapshot_date", "date"),
    ("variant", "string"),
    ("start_date", "date"),
    ("end_date", "date"),
    ("report_basis", "string"),
    ("row_seq", "int"),
    ("depth", "int"),
    ("row_type", "string"),
    ("row_group", "string"),
    ("section_path", "string"),
    ("section", "string"),
    ("section_id", "string"),
    ("label", "string"),
    ("label_id", "string"),
]
AUDIT_COLUMNS: list[tuple[str, str]] = [("run_id", "string"), ("report_time", "timestamp")]
RESERVED = {c for c, _ in META_COLUMNS + AUDIT_COLUMNS}

PATH_SEP = " > "


# -- config -------------------------------------------------------------------------


@dataclass(frozen=True)
class ReportSpec:
    name: str                                   # QBO report name, e.g. "TrialBalance"
    table: str                                  # silver table, e.g. "rpt_trial_balance"
    variants: dict[str, dict[str, str]]         # variant -> request params (date tokens allowed)
    params: dict[str, str] = field(default_factory=dict)  # fixed params for every variant
    enabled: bool = True


@dataclass(frozen=True)
class ReportsConfig:
    fiscal_year_start_month: int
    timezone: str
    reports: dict[str, ReportSpec]


def snake(name: str) -> str:
    """'AgedReceivableDetail' -> 'aged_receivable_detail'; 'Open Balance' -> 'open_balance'."""
    text = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name.strip())
    text = re.sub(r"[^A-Za-z0-9]+", "_", text).strip("_").lower()
    return text


def load_reports_config(path: str | Path = DEFAULT_REPORTS_FILE) -> ReportsConfig:
    path = Path(path)
    if not path.exists():
        raise ConfigError(f"Reports config not found: {path}")
    raw = yaml.safe_load(path.read_text()) or {}
    fy = int(raw.get("fiscal_year_start_month", 1))
    if not 1 <= fy <= 12:
        raise ConfigError(f"fiscal_year_start_month must be 1-12, got {fy}")
    defaults = {k: str(v) for k, v in (raw.get("default_params") or {}).items()}

    reports: dict[str, ReportSpec] = {}
    for name, cfg in (raw.get("reports") or {}).items():
        cfg = dict(cfg or {})
        variants = cfg.get("variants") or {}
        if not variants:
            raise ConfigError(f"{name}: at least one variant is required in {path}")
        clean: dict[str, dict[str, str]] = {}
        for vname, vparams in variants.items():
            if not re.fullmatch(r"[a-z][a-z0-9_]*", str(vname)):
                raise ConfigError(f"{name}: variant name {vname!r} must be lower_snake")
            vparams = {k: str(v) for k, v in (vparams or {}).items()}
            for key, value in vparams.items():
                if key.endswith("date") and value not in DATE_TOKENS and to_date(value) is None:
                    raise ConfigError(
                        f"{name}.{vname}.{key}: {value!r} is neither a date nor one of {sorted(DATE_TOKENS)}"
                    )
            clean[str(vname)] = vparams
        params = dict(defaults) if cfg.get("use_default_params", True) else {}
        params.update({k: str(v) for k, v in (cfg.get("params") or {}).items()})
        reports[name] = ReportSpec(
            name=name,
            table=cfg.get("table") or f"rpt_{snake(name)}",
            variants=clean,
            params=params,
            enabled=bool(cfg.get("enabled", True)),
        )
    return ReportsConfig(fiscal_year_start_month=fy, timezone=str(raw.get("timezone", "America/New_York")),
                         reports=reports)


def select_reports(config: ReportsConfig, names: list[str]) -> list[ReportSpec]:
    """Enabled reports, or exactly the named ones (unknown or disabled names are errors)."""
    if not names:
        return [r for r in config.reports.values() if r.enabled]
    unknown = [n for n in names if n not in config.reports]
    if unknown:
        raise ConfigError(f"Unknown report(s): {unknown}. Known: {sorted(config.reports)}")
    disabled = [n for n in names if not config.reports[n].enabled]
    if disabled:
        raise ConfigError(f"Report(s) disabled in config: {disabled}")
    return [config.reports[n] for n in names]


# -- dates --------------------------------------------------------------------------


def default_as_of(tz: str = "America/New_York", now: datetime | None = None) -> date:
    """Yesterday in the company's timezone: the last complete day."""
    now = now or datetime.now(ZoneInfo(tz))
    if now.tzinfo is None:
        now = now.replace(tzinfo=ZoneInfo(tz))
    return now.astimezone(ZoneInfo(tz)).date() - timedelta(days=1)


def date_tokens(as_of: date, fiscal_year_start_month: int = 1) -> dict[str, date]:
    month_start = as_of.replace(day=1)
    prior_month_end = month_start - timedelta(days=1)
    fy_year = as_of.year if as_of.month >= fiscal_year_start_month else as_of.year - 1
    return {
        "as_of": as_of,
        "month_start": month_start,
        "fy_start": date(fy_year, fiscal_year_start_month, 1),
        "prior_month_start": prior_month_end.replace(day=1),
        "prior_month_end": date(prior_month_end.year, prior_month_end.month,
                                monthrange(prior_month_end.year, prior_month_end.month)[1]),
    }


@dataclass(frozen=True)
class ReportRequest:
    report: str
    variant: str
    params: dict[str, str]


def plan_requests(spec: ReportSpec, as_of: date, fiscal_year_start_month: int = 1) -> list[ReportRequest]:
    tokens = date_tokens(as_of, fiscal_year_start_month)
    out = []
    for variant, vparams in spec.variants.items():
        params = dict(spec.params)
        for key, value in vparams.items():
            params[key] = tokens[value].isoformat() if value in tokens else value
        out.append(ReportRequest(report=spec.name, variant=variant, params=params))
    return out


# -- flattening ----------------------------------------------------------------------


def _meta(column: dict, name: str) -> str | None:
    return next((m.get("Value") for m in column.get("MetaData") or [] if m.get("Name") == name), None)


@dataclass(frozen=True)
class ReportColumn:
    key: str          # silver column name
    col_type: str     # QBO ColType: Money, Date, String, Account, Customer, ...

    @property
    def spark_type(self) -> str:
        if self.col_type == "Money":
            return MONEY
        if self.col_type == "Date":
            return "date"
        return "string"


def report_columns(report: dict) -> list[ReportColumn]:
    """Column keys in ColData order, made unique and safe as silver column names.

    Prefer the ColKey metadata (stable across title changes), then the title,
    then the type: TrialBalance and CustomerBalance send no ColKey and a blank
    title on their first column, whose type ('Account', 'Customer') is the best name.
    """
    cols: list[ReportColumn] = []
    seen: set[str] = set()
    for i, column in enumerate((report.get("Columns") or {}).get("Column") or []):
        key = snake(_meta(column, "ColKey") or column.get("ColTitle") or column.get("ColType") or "")
        if not key or not key[0].isalpha():
            key = f"col_{i}" if not key else f"c_{key}"
        if key in RESERVED:
            key = f"{key}_col"
        base, n = key, 2
        while key in seen or f"{key}_id" in RESERVED:
            key = f"{base}_{n}"
            n += 1
        seen.add(key)
        cols.append(ReportColumn(key=key, col_type=column.get("ColType") or "String"))
    return cols


def _typed(column: ReportColumn, raw: str | None) -> Any:
    if raw is None:
        return None
    raw = raw.strip()
    if column.col_type == "Money":
        text = raw.replace(",", "").replace("$", "")
        if text.startswith("(") and text.endswith(")"):
            text = "-" + text[1:-1]
        return to_decimal(text, _CENT)
    if column.col_type == "Date":
        return to_date(raw) if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw) else None
    return raw if raw != "" else None


@dataclass
class FlatReport:
    columns: list[ReportColumn]
    id_columns: list[str]            # report columns whose cells carried an id
    rows: list[dict[str, Any]]       # keyed by silver column name
    header: dict

    @property
    def schema(self) -> list[tuple[str, str]]:
        cols: list[tuple[str, str]] = []
        for c in self.columns:
            cols.append((c.key, c.spark_type))
            if c.key in self.id_columns:
                cols.append((f"{c.key}_id", "string"))
        return cols


def flatten_report(report: dict) -> FlatReport:
    """Walk the section/row tree depth first; one output row per Data or Summary row.

    Section headers become context (section_path, section, section_id) rather
    than rows. A Summary is emitted after the section's children, matching the
    order a reader sees in QBO.
    """
    columns = report_columns(report)
    rows: list[dict[str, Any]] = []
    id_columns: set[str] = set()

    def emit(col_data: list[dict], row_type: str, depth: int, group: str | None,
             path: list[tuple[str, str | None]]) -> None:
        first = col_data[0] if col_data else {}
        row: dict[str, Any] = {
            "row_seq": len(rows) + 1,
            "depth": depth,
            "row_type": row_type,
            "row_group": group,
            "section_path": PATH_SEP.join(p[0] for p in path) or None,
            "section": path[-1][0] if path else None,
            "section_id": (path[-1][1] or None) if path else None,
            "label": (first.get("value") or "").strip() or None,
            "label_id": first.get("id") or None,
        }
        for i, column in enumerate(columns):
            cell = col_data[i] if i < len(col_data) else {}
            row[column.key] = _typed(column, cell.get("value"))
            if cell.get("id"):
                id_columns.add(column.key)
                row[f"{column.key}_id"] = cell["id"]
        rows.append(row)

    def walk(node: Any, depth: int, path: list[tuple[str, str | None]]) -> None:
        if isinstance(node, list):
            for item in node:
                walk(item, depth, path)
            return
        if not isinstance(node, dict):
            return
        if "Row" in node and "ColData" not in node and "type" not in node:
            walk(node["Row"], depth, path)        # a bare {"Row": [...]} wrapper
            return

        col_data = node.get("ColData")
        if col_data and node.get("type") in (None, "Data"):
            emit(col_data, "Data", depth, node.get("group"), path)

        header_cells = (node.get("Header") or {}).get("ColData") or [{}]
        header = header_cells[0]
        # Section headers are normally just a label. If one ever carries amounts
        # (a parent customer with its own balance), keep it as a row so totals
        # still add up from the rows.
        if any((c.get("value") or "").strip() for c in header_cells[1:]):
            emit(header_cells, "Header", depth, node.get("group"), path)
        child_path = path
        if (header.get("value") or "").strip():
            child_path = path + [(header["value"].strip(), header.get("id"))]
        if "Rows" in node:
            walk(node["Rows"], depth + 1, child_path)
        summary = (node.get("Summary") or {}).get("ColData")
        if summary:
            emit(summary, "Summary", depth, node.get("group"), child_path)

    walk(report.get("Rows") or {}, 0, [])
    for row in rows:
        for key in id_columns:
            row.setdefault(f"{key}_id", None)
    ordered_ids = [c.key for c in columns if c.key in id_columns]
    return FlatReport(columns=columns, id_columns=ordered_ids, rows=rows, header=report.get("Header") or {})


def snapshot_rows(flat: FlatReport, *, snapshot_date: date, variant: str, run_id: str,
                  table_columns: list[str]) -> list[tuple]:
    """Rows as tuples in `table_columns` order; columns this report lacks are None."""
    header = flat.header
    meta = {
        "snapshot_date": snapshot_date,
        "variant": variant,
        "start_date": to_date(header.get("StartPeriod")),
        "end_date": to_date(header.get("EndPeriod")),
        "report_basis": header.get("ReportBasis"),
        "run_id": run_id,
        "report_time": to_timestamp(header.get("Time")),
    }
    return [tuple({**meta, **row}.get(c) for c in table_columns) for row in flat.rows]


def merged_schema(flats: list[FlatReport]) -> list[tuple[str, str]]:
    """Table columns for one report across its variants: meta, report columns, audit."""
    seen: dict[str, str] = {}
    for flat in flats:
        for name, spark_type in flat.schema:
            seen.setdefault(name, spark_type)
    return META_COLUMNS + list(seen.items()) + AUDIT_COLUMNS


# -- tie-out checks --------------------------------------------------------------------


class ReportCheckFailed(RuntimeError):
    pass


def _money_columns(flat: FlatReport) -> list[str]:
    return [c.key for c in flat.columns if c.col_type == "Money"]


def _summary(flat: FlatReport, group: str) -> dict | None:
    return next((r for r in flat.rows if r["row_type"] == "Summary" and r["row_group"] == group), None)


def check_report(name: str, flat: FlatReport, tolerance: Decimal = Decimal("0.01")) -> list[str]:
    """Return problems; empty means the snapshot ties to its own totals.

      every report      flattening found at least one row
      TrialBalance      TOTAL debits == TOTAL credits
      BalanceSheet      TOTAL ASSETS == TOTAL LIABILITIES AND EQUITY
      GrandTotal rows   (TrialBalance, CustomerBalance) the non-Summary rows
                        add up to the TOTAL row, column by column: proves the
                        flattening dropped nothing
    """
    problems: list[str] = []
    no_data = any(o.get("Name") == "NoReportData" and str(o.get("Value")).lower() == "true"
                  for o in flat.header.get("Option") or [])
    if not flat.rows:
        if not no_data:
            problems.append(f"{name}: no rows, and QBO did not flag NoReportData")
        return problems
    money = _money_columns(flat)

    grand = _summary(flat, "GrandTotal")
    if grand is not None:
        for col in money:
            total = grand.get(col) or Decimal(0)
            summed = sum((r.get(col) or Decimal(0)) for r in flat.rows if r["row_type"] != "Summary")
            if abs(summed - total) > tolerance:
                problems.append(f"{name}: Data rows sum to {summed} in {col}, TOTAL row says {total}")

    if name == "TrialBalance" and grand is not None and len(money) >= 2:
        debit, credit = (grand.get(money[0]) or Decimal(0)), (grand.get(money[1]) or Decimal(0))
        if abs(debit - credit) > tolerance:
            problems.append(f"TrialBalance: debits {debit} != credits {credit}")

    if name == "BalanceSheet" and money:
        assets, le = _summary(flat, "TotalAssets"), _summary(flat, "TotalLiabilitiesAndEquity")
        if assets is None or le is None:
            problems.append("BalanceSheet: TOTAL ASSETS or TOTAL LIABILITIES AND EQUITY row missing")
        else:
            a, b = assets.get(money[0]) or Decimal(0), le.get(money[0]) or Decimal(0)
            if abs(a - b) > tolerance:
                problems.append(f"BalanceSheet: assets {a} != liabilities and equity {b}")
    return problems


def bronze_key(report: str, snapshot_date: date, variant: str) -> str:
    return f"bronze/qbo/_reports/{report}/snapshot_date={snapshot_date.isoformat()}/{variant}.json.gz"
