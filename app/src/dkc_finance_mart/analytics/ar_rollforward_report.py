"""Multi-period A/R roll-forward: Excel and HTML.

A single period tells you whether that month tied. A series tells you whether the
variance is noise or a trend — and because closed periods keep moving, it also
shows whether a month you signed off still says what it said.

Every period is measured on the same basis so the columns are comparable, and the
as-of date is stated on the report. Without it the figures are not reproducible:
January reads 1,345.00 as of 2026-07-18 and 5,833.03 today, both correctly.
"""

from __future__ import annotations

import calendar
from dataclasses import dataclass
from pathlib import Path

from .ar_rollforward import ArRollforward
from .report_style import CSS

PAYMENT_TYPES = ["Check", "EFT", "Credit Memo", "Credit Card", "Cash"]


def periods_between(start: str, end: str) -> list[str]:
    """Inclusive list of YYYY-MM periods."""
    def key(p: str) -> int:
        year, month = (int(x) for x in p.split("-"))
        if not 1 <= month <= 12:
            raise ValueError(f"Period must be YYYY-MM, got {p!r}")
        return year * 12 + (month - 1)

    first, last = key(start), key(end)
    if last < first:
        raise ValueError(f"{end} precedes {start}")
    out = []
    for n in range(first, last + 1):
        year, month = divmod(n, 12)
        out.append(f"{year:04d}-{month + 1:02d}")
    return out


def month_label(period: str) -> str:
    year, month = (int(x) for x in period.split("-"))
    return f"{calendar.month_abbr[month]} {year}"


@dataclass
class Series:
    periods: list[ArRollforward]
    as_of: str | None = None
    tolerance: float = 1.00

    @property
    def evaluable(self) -> list[ArRollforward]:
        return [p for p in self.periods if p.evaluable]

    @property
    def invoiced(self) -> float:
        return round(sum(p.aspire.invoiced for p in self.periods), 2)

    @property
    def payments(self) -> float:
        return round(sum(p.aspire.payments for p in self.periods), 2)

    @property
    def opening(self) -> float | None:
        return self.periods[0].qbo_open if self.periods else None

    @property
    def closing(self) -> float | None:
        return self.periods[-1].qbo_close if self.periods else None

    @property
    def cumulative_variance(self) -> float:
        """Sum of monthly variances — the net unexplained movement for the run."""
        return round(sum(p.variance for p in self.evaluable), 2)

    @property
    def worst(self) -> ArRollforward | None:
        rows = self.evaluable
        return max(rows, key=lambda p: abs(p.variance)) if rows else None

    @property
    def failing(self) -> list[ArRollforward]:
        return [p for p in self.evaluable if not p.passes]

    @property
    def not_closed(self) -> list[ArRollforward]:
        return [p for p in self.periods if not p.evaluable]

    def payment_matrix(self) -> dict[str, dict[str, float]]:
        out: dict[str, dict[str, float]] = {}
        for period in self.periods:
            row = dict(period.aspire.by_payment_type)
            row["cash subtotal"] = period.aspire.cash_payments
            out[period.period] = row
        return out

    def as_dict(self) -> dict:
        return {
            "as_of": self.as_of or "current",
            "periods": [p.as_dict() for p in self.periods],
            "invoiced": self.invoiced,
            "payments": self.payments,
            "opening": self.opening,
            "closing": self.closing,
            "cumulative_variance": self.cumulative_variance,
            "failing_periods": [p.period for p in self.failing],
            "not_closed_periods": [p.period for p in self.not_closed],
        }


def status_of(period: ArRollforward) -> tuple[str, str]:
    """(css class, label) for a period."""
    if not period.evaluable:
        return "watch", "Not closed"
    if period.passes:
        return "current", "Ties"
    return ("critical", "Variance") if abs(period.variance) >= 10_000 else (
        "high", "Variance")


# -- excel -----------------------------------------------------------------


def write_xlsx(series: Series, path: str | Path) -> Path:
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    money = '#,##0.00;(#,##0.00);"-"'
    bold = Font(bold=True)
    head = PatternFill("solid", fgColor="EEF1EC")
    book = Workbook()

    # --- Rollforward -----------------------------------------------------
    sheet = book.active
    sheet.title = "Rollforward"
    sheet["A1"] = "DKC Landscaping — Accounts Receivable Roll-Forward"
    sheet["A1"].font = Font(bold=True, size=13)
    sheet["A2"] = (f"Aspire subledger flows against the QuickBooks "
                   f"\"Aspire System\" A/R balance")
    sheet["A3"] = f"As of {series.as_of or 'current state'}"

    columns = ["Period", "Beginning A/R", "Invoiced", "Inv #", "Payments",
               "Pmt #", "Implied close", "Actual close", "Variance",
               "Status", "Export JE", "Lag days"]
    header_row = 5
    for col, label in enumerate(columns, start=1):
        cell = sheet.cell(row=header_row, column=col, value=label)
        cell.font = bold
        cell.fill = head

    r = header_row + 1
    for period in series.periods:
        _, label = status_of(period)
        values = [
            month_label(period.period), period.qbo_open, period.aspire.invoiced,
            period.aspire.invoice_count, period.aspire.payments,
            period.aspire.payment_count, period.implied_close, period.qbo_close,
            period.variance if period.evaluable else None, label,
            period.export.journal_entry_id if period.export else None,
            period.export.days_after_period_end if period.export else None,
        ]
        for col, value in enumerate(values, start=1):
            cell = sheet.cell(row=r, column=col, value=value)
            if col in (2, 3, 5, 7, 8, 9):
                cell.number_format = money
        r += 1

    first, last = header_row + 1, r - 1
    sheet.cell(row=r, column=1, value="TOTAL").font = bold
    for col in (3, 4, 5, 6, 9):
        letter = get_column_letter(col)
        cell = sheet.cell(row=r, column=col, value=f"=SUM({letter}{first}:{letter}{last})")
        cell.font = bold
        if col in (3, 5, 9):
            cell.number_format = money

    sheet.column_dimensions["A"].width = 12
    for col in range(2, len(columns) + 1):
        sheet.column_dimensions[get_column_letter(col)].width = 15
    sheet.freeze_panes = sheet.cell(row=header_row + 1, column=2)

    # --- Payments by type ------------------------------------------------
    pay = book.create_sheet("Payments")
    matrix = series.payment_matrix()
    cols = ["Period"] + PAYMENT_TYPES + ["cash subtotal"]
    for col, label in enumerate(cols, start=1):
        cell = pay.cell(row=1, column=col, value=label)
        cell.font = bold
        cell.fill = head
    for row_index, period in enumerate(series.periods, start=2):
        pay.cell(row=row_index, column=1, value=month_label(period.period))
        row = matrix[period.period]
        for col, key in enumerate(cols[1:], start=2):
            cell = pay.cell(row=row_index, column=col, value=row.get(key) or None)
            cell.number_format = money
    pay["A" + str(len(series.periods) + 3)] = (
        "Credit memos reduce A/R but never reach the bank, so the cash subtotal "
        "is what should appear in deposits.")
    pay.column_dimensions["A"].width = 12
    for col in range(2, len(cols) + 1):
        pay.column_dimensions[get_column_letter(col)].width = 16

    # --- Diagnostics: the charge side ------------------------------------
    diag = book.create_sheet("Diagnostics")
    diag["A1"] = "Charge side — QBO A/R journal lines for the Aspire customer"
    diag["A1"].font = bold
    diag["A2"] = ("Compared against Aspire invoiced, not against balance movement: "
                  "payments reach QBO as Payment transactions, not journal entries.")
    cols = ["Period", "Month-end export", "Other postings", "Other JEs",
            "Total charges", "Aspire invoiced", "Difference", "A/R lines"]
    for col, label in enumerate(cols, start=1):
        cell = diag.cell(row=4, column=col, value=label)
        cell.font = bold
        cell.fill = head
    for row_index, period in enumerate(series.periods, start=5):
        values = [month_label(period.period), period.eom_movement,
                  period.other_movement, period.other_entries,
                  period.journal_movement, period.aspire.invoiced,
                  period.charges_vs_invoiced, period.ar_line_count]
        for col, value in enumerate(values, start=1):
            cell = diag.cell(row=row_index, column=col, value=value)
            if col in (2, 3, 5, 6, 7):
                cell.number_format = money
    diag.column_dimensions["A"].width = 12
    for col in range(2, len(cols) + 1):
        diag.column_dimensions[get_column_letter(col)].width = 17

    book.save(path)
    return path


# -- html ------------------------------------------------------------------


def _money(value: float | None) -> str:
    if value is None:
        return "—"
    return f"({abs(value):,.0f})" if value < 0 else f"{value:,.0f}"


def render(series: Series) -> str:
    rows = ""
    for period in series.periods:
        css, label = status_of(period)
        variance = _money(period.variance) if period.evaluable else "—"
        rows += (
            f"<tr><td>{month_label(period.period)}</td>"
            f"<td class='num'>{_money(period.qbo_open)}</td>"
            f"<td class='num'>{_money(period.aspire.invoiced)}</td>"
            f"<td class='num'>{_money(period.aspire.payments)}</td>"
            f"<td class='num'>{_money(period.implied_close)}</td>"
            f"<td class='num'>{_money(period.qbo_close)}</td>"
            f"<td class='num'>{variance}</td>"
            f"<td><span class='chip {css}'>{label}</span></td></tr>"
        )

    cards = ""
    for period in series.failing:
        cards += f"""<article class="account {status_of(period)[0]}">
  <div class="acct-head">
    <span class="name">{month_label(period.period)}</span>
    <span class="chip {status_of(period)[0]}">Variance {_money(period.variance)}</span>
    <span class="amt num">{_money(period.qbo_close)}</span>
  </div>
  <div class="facts">
    <span>Aspire net <b class='num'>{_money(period.aspire.net_movement)}</b></span>
    <span>QBO movement <b class='num'>{_money(period.qbo_movement)}</b></span>
    <span>credit memos <b class='num'>{_money(period.aspire.non_cash)}</b></span>
    <span>cash expected in deposits <b class='num'>{_money(period.aspire.cash_payments)}</b></span>
  </div>
  <div class="buckets">
    <span class="bk">month-end export <b class='num'>{_money(period.eom_movement)}</b></span>
    <span class="bk{' hot' if abs(period.other_movement) > 1 else ''}">other postings
      <b class='num'>{_money(period.other_movement)}</b> ({period.other_entries} JE)</span>
    <span class="bk">charges less invoiced
      <b class='num'>{_money(period.charges_vs_invoiced)}</b></span>
  </div>
  <ul class="actions">
    <li>QuickBooks relieves A/R when cash is <em>deposited</em>; Aspire relieves it
    when a payment is <em>allocated</em>. At a month end the gap is whatever was
    received but not yet banked — the mechanism that accounted for January's
    1,345.00 exactly.</li>
    {"<li>" + str(period.other_entries) + " posting(s) outside the month-end export moved A/R by "
     + _money(period.other_movement) + ". Reconciling against the summary entry alone would "
     "leave this as an unexplained residual.</li>" if abs(period.other_movement) > 1 else ""}
  </ul>
</article>"""

    pay_head = "".join(f"<th>{t}</th>" for t in PAYMENT_TYPES)
    matrix = series.payment_matrix()
    pay_rows = ""
    for period in series.periods:
        row = matrix[period.period]
        cells = "".join(
            f"<td class='num'>{_money(row.get(t))}</td>" for t in PAYMENT_TYPES)
        pay_rows += (f"<tr><td>{month_label(period.period)}</td>{cells}"
                     f"<td class='num'>{_money(row.get('cash subtotal'))}</td></tr>")

    banner = ""
    if series.not_closed:
        names = ", ".join(month_label(p.period) for p in series.not_closed)
        banner = (f"<span class='badge'>{names}: export not posted — "
                  "not evaluable</span>")

    first = series.periods[0]
    last = series.periods[-1]
    return f"""<title>DKC A/R Roll-Forward — {month_label(first.period)} to {month_label(last.period)}</title>
<style>{CSS}</style>
<div class="wrap">
  <header>
    <span class="eyebrow">DKC Landscaping and Lawn Maintenance Service</span>
    <h1>Accounts receivable roll-forward</h1>
    <span class="sub num">{month_label(first.period)} – {month_label(last.period)} ·
      as of {series.as_of or 'current state'}</span>
    {banner}
  </header>

  <section>
    <h2>Position</h2>
    <div class="band">
      <div class="stat"><span class="eyebrow">Invoiced</span>
        <span class="v num">{_money(series.invoiced)}</span>
        <span class="m">{len(series.periods)} periods</span></div>
      <div class="stat"><span class="eyebrow">Payments &amp; credits</span>
        <span class="v num">{_money(series.payments)}</span>
        <span class="m">applied to A/R</span></div>
      <div class="stat"><span class="eyebrow">Closing A/R</span>
        <span class="v num">{_money(series.closing)}</span>
        <span class="m">from {_money(series.opening)} opening</span></div>
      <div class="stat {'flag' if abs(series.cumulative_variance) > series.tolerance else ''}">
        <span class="eyebrow">Cumulative variance</span>
        <span class="v num">{_money(series.cumulative_variance)}</span>
        <span class="m">{len(series.failing)} of {len(series.evaluable)} periods do not tie</span></div>
    </div>
  </section>

  <section style="display:flex;flex-direction:column;gap:1rem">
    <h2>Period by period</h2>
    <p>Beginning balance plus Aspire invoiced less payments and credits should
    equal the closing balance QuickBooks carries on the Aspire customer.</p>
    <div class="scroll">
      <table class="tail">
        <thead><tr><th>Period</th><th>Beginning</th><th>Invoiced</th>
          <th>Payments</th><th>Implied close</th><th>Actual close</th>
          <th>Variance</th><th>Status</th></tr></thead>
        <tbody>{rows}</tbody>
      </table>
    </div>
  </section>

  {'<section style="display:flex;flex-direction:column;gap:1rem"><h2>Periods that do not tie</h2>' + cards + '</section>' if cards else ''}

  <section style="display:flex;flex-direction:column;gap:1rem">
    <h2>Payments by type</h2>
    <p>Credit memos reduce A/R but never reach the bank, so the cash subtotal is
    what should appear in deposits.</p>
    <div class="scroll">
      <table class="tail">
        <thead><tr><th>Period</th>{pay_head}<th>Cash subtotal</th></tr></thead>
        <tbody>{pay_rows}</tbody>
      </table>
    </div>
  </section>

  <footer>
    <span>Aspire payments are summed from allocations, not face amounts: A/R is
    relieved when a payment is applied. Only 1 of January's 38 credit memos was
    applied inside January — the rest arrived over the following seven months.</span>
    <span>Because closed periods keep moving, a roll-forward is only reproducible
    together with its as-of date. This run is
    <strong>{series.as_of or 'current state'}</strong>.</span>
  </footer>
</div>"""


def write_html(series: Series, path: str | Path) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render(series))
    return path
