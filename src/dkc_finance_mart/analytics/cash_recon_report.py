"""Workbook export for the weekly cash reconciliation.

Written in the layout of CashFlow_Weekly_*.xlsx so it drops into the existing
process instead of beside it. Two tabs:

    9.27.26         the next snapshot, laid out exactly like a tab of the source
                    workbook. The header positions are the week-end actuals from
                    QBO and Aspire rather than typed figures; the weeks still
                    ahead are carried from the forecast snapshot. Every derived
                    header input carries a cell comment saying where it came
                    from, and inputs with no system of record are carried from
                    the snapshot and say so.
    Recon 9.27.26   the week just reconciled: forecast vs actual, the bills that
                    were planned beside the payments that were made, the deposit
                    tie and the bank roll. Same fonts, formats and label column,
                    with totals and variances as live formulas.

What is carried, not derived
---------------------------
Two inputs have no counterpart in either system, so they are copied from the
snapshot and flagged:

- the Monthly / Non-Monthly A/R split. Aspire gives total open A/R; the split is
  a judgment the forecast's collection percentages are applied to. Monthly is
  carried and Non-Monthly absorbs the rest, so the total is the actual.
- "Credit Card - Chase Ink", which does not exist in the chart of accounts.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import replace
from pathlib import Path

from .cash_flow import (
    CASH_ACCOUNT_MAP,
    FMT_CENTS,
    FMT_WEEK_DATE,
    QBO_ACCOUNT_MAP,
    ROW_BILLS_HEADER,
    ROW_TOTAL,
    CashFlow,
    parse_date,
    tab_label,
    write_sheet,
)
from .cash_recon import WeeklyCashRecon, disbursements_by_payee

# The source workbook's own formulas: =100000-C17 and =250000-C18. Used only when
# no snapshot is given to read the limits from.
DEFAULT_LOC_LIMITS = {
    "WF LOC (Used/Available)": 100_000.0,
    "Penn Community Bank LOC (Used/Available)": 250_000.0,
}

ROW_BILLS_PAID = "Bills Paid Week:"


def _short(date: dt.date) -> str:
    return f"{date.month}/{date.day}/{date:%y}"


# -- the next snapshot -----------------------------------------------------


def roll_forward(
    recon: WeeklyCashRecon,
    flow: CashFlow | None = None,
    aspire_ar: float | None = None,
    as_of: str | None = None,
    balances: dict[str, float] | None = None,
    undeposited: float | None = None,
) -> tuple[CashFlow, dict[str, str]]:
    """The snapshot as it stands at the end of the reconciled week.

    Returns the new CashFlow and the provenance note for each header input.
    Weeks that have already started are dropped and the rest renumbered from 1.

    `as_of` with `balances` (a balance sheet by account name at that date) dates
    the positions somewhere other than the week end — to line a generated tab up
    with a hand-made one dated mid-week. `undeposited` is Aspire's payments not
    yet in a bank deposit; given, or when the snapshot uses the Undeposited
    layout, the tab is written in that layout.
    """
    end = dt.date.fromisoformat(as_of or recon.end_date)
    stamp = _short(end)
    balances = recon.closing_balances if balances is None else balances
    notes: dict[str, str] = {}
    snapshot = f"snapshot {flow.as_of}" if flow else "no snapshot"

    def qbo(name: str) -> float:
        return round(balances.get(name, 0.0), 2)

    def qbo_note(name: str) -> str:
        if name in balances:
            return f"QBO: {name} at {stamp}"
        return f"QBO: {name} not on the {stamp} balance sheet, so 0"

    # A/R: total from Aspire, split carried.
    carried_monthly = flow.ar_monthly if flow else 0.0
    if aspire_ar is None:
        ar_total = flow.ar_total if flow else 0.0
        notes["ar_non_monthly"] = f"Aspire unavailable; carried from {snapshot}"
    else:
        ar_total = round(aspire_ar, 2)
        notes["ar_non_monthly"] = (
            f"Aspire open invoices ({ar_total:,.2f}) less carried Monthly. "
            "AmountRemaining is current, so this is A/R at run time."
        )
    notes["ar_monthly"] = (
        f"Carried from {snapshot}: the Monthly split has no system of record"
    )

    cash = {}
    for key, name in CASH_ACCOUNT_MAP.items():
        cash[key] = qbo(name)
        notes[key] = qbo_note(name)

    snapshot_cards = {c["name"]: c["balance"] for c in (flow.credit_cards if flow else [])}
    card_names = list(snapshot_cards) or [
        name for name in QBO_ACCOUNT_MAP if name not in DEFAULT_LOC_LIMITS
    ]
    cards = []
    for name in card_names:
        account = QBO_ACCOUNT_MAP.get(name, "")
        if account:
            cards.append({"name": name, "balance": qbo(account)})
            notes[name] = qbo_note(account)
        else:
            cards.append({"name": name, "balance": snapshot_cards.get(name, 0.0)})
            notes[name] = f"No QBO account; carried from {snapshot}"

    snapshot_lines = {line["name"]: line for line in (flow.credit_lines if flow else [])}
    lines = []
    for name in (list(snapshot_lines) or list(DEFAULT_LOC_LIMITS)):
        old = snapshot_lines.get(name)
        limit = (old["used"] + old["available"]) if old else DEFAULT_LOC_LIMITS.get(name, 0.0)
        account = QBO_ACCOUNT_MAP.get(name, "")
        used = qbo(account) if account else (old["used"] if old else 0.0)
        lines.append({"name": name, "used": used, "available": round(limit - used, 2)})
        notes[name] = qbo_note(account) if account else f"Carried from {snapshot}"

    weeks = []
    for week in sorted(flow.weeks if flow else [], key=lambda w: w.week):
        if parse_date(week.start) <= end:
            continue
        weeks.append(replace(week, week=len(weeks) + 1, expected_surplus=None))

    future = [p for p in (flow.future_payments if flow else [])
              if not p.get("due") or parse_date(p["due"]) > end]

    if undeposited is not None:
        cash_undeposited = round(undeposited, 2)
        notes["cash_undeposited"] = (
            "Aspire: cash payments not yet in a bank deposit (current state)")
    elif flow and flow.cash_undeposited is not None:
        cash_undeposited = flow.cash_undeposited
        notes["cash_undeposited"] = f"Aspire unavailable; carried from {snapshot}"
    else:
        cash_undeposited = None

    rolled = CashFlow(
        as_of=end.isoformat(),
        title=flow.title if flow else "DKC Landscaping",
        tab_name=tab_label(end),
        ar_total=ar_total,
        ar_monthly=carried_monthly,
        ar_non_monthly=round(ar_total - carried_monthly, 2),
        cash_total=round(cash["cash_pcb"] + cash["cash_wf"] + (cash_undeposited or 0.0), 2),
        cash_pcb=cash["cash_pcb"],
        cash_wf=cash["cash_wf"],
        cash_note=f"(QBO book balances at {stamp})",
        credit_cards=cards,
        credit_lines=lines,
        weeks=weeks,
        future_payments=future,
        cash_undeposited=cash_undeposited,
    )
    return rolled, notes


# -- the reconciliation tab ------------------------------------------------


def write_recon_sheet(sheet, recon: WeeklyCashRecon, flow: CashFlow | None = None) -> None:
    """The reconciled week, in the source workbook's visual language.

    System figures are black, not blue: blue means typed in the source, and
    nothing on this tab is typed. Totals, differences and gaps are formulas.
    """
    from openpyxl.styles import Border, Font, Side

    bold = Font(name="Calibri", size=11, bold=True)
    red_bold = Font(name="Calibri", size=11, bold=True, color="FFC00000")
    underline = Border(bottom=Side(style="thin"))
    start = dt.date.fromisoformat(recon.start_date)
    end = dt.date.fromisoformat(recon.end_date)

    def put(ref, value, fmt=None, font=None, border=None):
        cell = sheet[ref]
        cell.value = value
        if fmt:
            cell.number_format = fmt
        if font:
            cell.font = font
        if border:
            cell.border = border
        return cell

    def amounts(r, label, amount, label_font=None, fmt=FMT_CENTS):
        put(f"A{r}", label, font=label_font)
        put(f"C{r}", amount, fmt, label_font)

    status = "PASS" if recon.passes else "VARIANCE"
    if recon.passes and recon.has_pending:
        status = "PASS, PENDING"

    put("A1", flow.title if flow else "DKC Landscaping", font=bold)
    put("A2", f"Weekly Cash Reconciliation {_short(start)} - {_short(end)}", font=bold)
    put("A3", "Status", font=bold)
    put("C3", status, font=bold if recon.passes else red_bold)
    r = 5

    f = recon.forecast
    if f:
        put(f"A{r}", f"Forecast vs Actual (snapshot {f['snapshot_as_of']}, week {f['week']})",
            font=bold)
        for col, title in zip("CDE", ("Forecast", "Actual", "Variance")):
            put(f"{col}{r}", title, font=bold, border=underline)
        r += 1
        first = r
        for label, planned, actual in (
            ("Receipts", f["forecast_receipts"], f["actual_receipts"]),
            ("Bills / Disbursements", f["forecast_bills"], f["actual_disbursements"]),
        ):
            put(f"A{r}", label)
            put(f"C{r}", planned, FMT_CENTS)
            put(f"D{r}", actual, FMT_CENTS)
            put(f"E{r}", f"=D{r}-C{r}", FMT_CENTS)
            r += 1
        if abs(f["actual_other_inflows"]) > recon.tolerance:
            put(f"A{r}", "Other Inflows (journal entries, loan draws)")
            put(f"C{r}", 0, FMT_CENTS)
            put(f"D{r}", f["actual_other_inflows"], FMT_CENTS)
            put(f"E{r}", f"=D{r}-C{r}", FMT_CENTS)
            other = r
            r += 1
        else:
            other = None
        put(f"A{r}", "Net Cash", font=bold)
        for col in "CD":
            extra = f"+{col}{other}" if other else ""
            put(f"{col}{r}", f"={col}{first}-{col}{first + 1}{extra}", FMT_CENTS, bold)
        put(f"E{r}", f"=D{r}-C{r}", FMT_CENTS, bold)
        r += 2

        # The planned week in exactly the forecast tab's block format, then
        # what was actually paid in the same format, for a line-by-line read.
        put(f"A{r}", ROW_BILLS_HEADER, font=bold)
        put(f"B{r}", dt.datetime.combine(start, dt.time()), FMT_WEEK_DATE, bold)
        put(f"C{r}", f"=B{r}+6", FMT_WEEK_DATE, bold)
        put(f"D{r}", "Week:", font=bold)
        put(f"E{r}", f["week"], font=bold)
        r += 1
        r = _bill_block(put, r, [(b["name"], b["amount"]) for b in f["planned_bills"]],
                        bold, underline)
        r += 1

    paid = disbursements_by_payee(recon.rolls)
    put(f"A{r}", ROW_BILLS_PAID, font=bold)
    put(f"B{r}", dt.datetime.combine(start, dt.time()), FMT_WEEK_DATE, bold)
    put(f"C{r}", f"=B{r}+6", FMT_WEEK_DATE, bold)
    r += 1
    r = _bill_block(put, r, paid, bold, underline)
    r += 1

    tie = recon.deposits
    put(f"A{r}", "Deposits (Aspire vs QBO)", font=bold)
    r += 1
    amounts(r, "Aspire Bank Deposits", tie.aspire_total)
    amounts(r + 1, "QBO Deposits", tie.qbo_total)
    put(f"A{r + 2}", "Difference", font=bold)
    put(f"C{r + 2}", f"=C{r}-C{r + 1}", FMT_CENTS, bold)
    put(f"A{r + 3}", "Matched One-to-One")
    put(f"C{r + 3}", tie.matched_in_week)
    r += 4
    for title, items, font in (
        ("Missing in QBO", tie.missing_in_qbo, red_bold),
        ("Pending, Not Yet Sent to Accounting", tie.pending, bold),
        ("QBO Only, No Aspire Origin (review)", tie.qbo_only, bold),
    ):
        if not items:
            continue
        put(f"A{r}", title, font=font)
        r += 1
        r = _deposit_rows(put, r, [(f"#{d.id}  {d.account}".rstrip(), d.date, d.amount)
                                   for d in items], bold, underline)
    if tie.amount_differences:
        put(f"A{r}", "Amount Differs (Aspire less QBO)", font=red_bold)
        r += 1
        r = _deposit_rows(put, r, [(f"Aspire #{a.id} {a.amount:,.2f} / QBO #{q.id} {q.amount:,.2f}",
                                    a.date, round(a.amount - q.amount, 2))
                                   for a, q in tie.amount_differences], bold, underline)
    if tie.timing:
        put(f"A{r}", "Timing, Dated Across the Week Boundary", font=bold)
        r += 1
        r = _deposit_rows(put, r, [(f"Aspire #{a.id} / QBO #{q.id} ({q.date})", a.date, a.amount)
                                   for a, q in tie.timing], bold, underline)
    r += 1

    receipts = recon.receipts
    put(f"A{r}", "Aspire Receipts", font=bold)
    r += 1
    amounts(r, f"Cash Payments ({receipts.cash_count})", receipts.cash_total)
    amounts(r + 1, "Credit Memos (non-cash)", receipts.non_cash_total)
    amounts(r + 2, f"Not Yet Deposited ({len(receipts.undeposited)})",
            receipts.undeposited_total)
    r += 4

    put(f"A{r}", "Bank Roll (QBO)", font=bold)
    r += 1
    for roll in recon.rolls:
        put(f"A{r}", roll.account_name, font=bold)
        r += 1
        amounts(r, f"Opening {_short(start - dt.timedelta(days=1))}", roll.open)
        amounts(r + 1, f"Ledger Lines ({len(roll.lines)})", roll.line_total)
        sheet[f"C{r + 1}"].border = underline
        amounts(r + 2, f"Closing {_short(end)}", roll.close)
        put(f"A{r + 3}", "Unexplained", font=bold)
        put(f"C{r + 3}", f"=C{r + 2}-C{r}-C{r + 1}", FMT_CENTS,
            bold if roll.passes else red_bold)
        r += 5

    sheet.column_dimensions["A"].width = 49.140625
    sheet.column_dimensions["B"].width = 10.5703125
    for col in "CDE":
        sheet.column_dimensions[col].width = 15


def _bill_block(put, r, items, bold, underline) -> int:
    first = r
    for i, (name, amount) in enumerate(items):
        put(f"A{r}", name)
        put(f"C{r}", amount, FMT_CENTS, border=underline if i == len(items) - 1 else None)
        r += 1
    put(f"A{r}", ROW_TOTAL, font=bold)
    put(f"C{r}", f"=SUM(C{first}:C{r - 1})" if items else 0, FMT_CENTS, bold)
    return r + 1


def _deposit_rows(put, r, items, bold, underline) -> int:
    first = r
    for i, (label, date, amount) in enumerate(items):
        put(f"A{r}", label)
        put(f"B{r}", dt.datetime.combine(dt.date.fromisoformat(date), dt.time()),
            FMT_WEEK_DATE)
        put(f"C{r}", amount, FMT_CENTS, border=underline if i == len(items) - 1 else None)
        r += 1
    put(f"A{r}", ROW_TOTAL, font=bold)
    put(f"C{r}", f"=SUM(C{first}:C{r - 1})", FMT_CENTS, bold)
    return r + 1


# -- workbook --------------------------------------------------------------


def write_xlsx(
    recon: WeeklyCashRecon,
    path: str | Path,
    flow: CashFlow | None = None,
    aspire_ar: float | None = None,
    recon_flow: CashFlow | None = None,
    **positions,
) -> Path:
    """Both tabs. `flow` is rolled forward; `recon_flow`, when the reconciled
    week was planned on a different tab, titles the Recon tab. `positions`
    passes through to roll_forward (as_of, balances, undeposited)."""
    from openpyxl import Workbook

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)

    rolled, notes = roll_forward(recon, flow, aspire_ar, **positions)
    book = Workbook()
    forecast_sheet = book.active
    forecast_sheet.title = rolled.tab_name[:31]
    write_sheet(forecast_sheet, rolled, notes)
    write_recon_sheet(book.create_sheet(f"Recon {rolled.tab_name}"[:31]), recon,
                      recon_flow or flow)
    book.save(path)
    return path


def default_filename(recon: WeeklyCashRecon, as_of: str | None = None) -> str:
    """CashFlow_Weekly_9.27.26.xlsx, the source workbook's naming."""
    return f"CashFlow_Weekly_{tab_label(dt.date.fromisoformat(as_of or recon.end_date))}.xlsx"


def compare_to_snapshot(generated: CashFlow, manual: CashFlow) -> list[dict]:
    """Each header input of a generated tab beside the hand-made one."""
    rows = []

    def add(label, ours, theirs):
        rows.append({"label": label, "generated": ours, "manual": theirs,
                     "delta": None if ours is None or theirs is None
                     else round(ours - theirs, 2)})

    add("AR Balance", generated.ar_total, manual.ar_total)
    add("  Monthly", generated.ar_monthly, manual.ar_monthly)
    add("  Non-Monthly", generated.ar_non_monthly, manual.ar_non_monthly)
    add("Cash Position", generated.cash_total, manual.cash_total)
    add("  PCB", generated.cash_pcb, manual.cash_pcb)
    add("  WF", generated.cash_wf, manual.cash_wf)
    add("  Undeposited", generated.cash_undeposited, manual.cash_undeposited)
    theirs = {c["name"]: c["balance"] for c in manual.credit_cards}
    for card in generated.credit_cards:
        add(card["name"], card["balance"], theirs.get(card["name"]))
    add("Total Credit Cards", generated.total_credit_cards, manual.total_credit_cards)
    theirs = {line["name"]: line["used"] for line in manual.credit_lines}
    for line in generated.credit_lines:
        add(line["name"], line["used"], theirs.get(line["name"]))
    return rows

