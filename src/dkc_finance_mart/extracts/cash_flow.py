"""Weekly cash-flow forecast, in the format of CashFlow_Weekly_*.xlsx.

What this document actually is
-----------------------------
An 8-week rolling treasury liquidity forecast, not a historical cash flow
statement. The Dropbox workbook holds 55 weekly snapshots, each with the same
shape: a current-position header, then eight forward weeks of planned bill
payments against assumed A/R collections.

The arithmetic, reverse-engineered and confirmed against all eight weeks of the
2026-08-11 snapshot:

    Total                     = sum of the week's bills
    Assumed received Checks   = pct_ar x ar_monthly        (NOT total A/R)
    Cash Surplus (Shortage)   = prior surplus
                                + assumed checks
                                + assumed monthly
                                - total bills

with the first week's "prior surplus" being the header Cash Position. The weekly
pct_ar schedule sums to exactly 1.00 across the eight weeks.

Why the inputs are not derived from QuickBooks and Aspire
--------------------------------------------------------
They cannot be. Compared against the QBO balance sheet at 2026-08-11:

    Penn Community      QBO 154,965.16   file  79,000    (-75,965)
    AMEX Gold           QBO  20,708.53   file  42,000    (+21,291)
    Chase Freedom       QBO   1,871.97   file   8,000    (+6,128)
    WF LOC              QBO  87,558.19   file  98,000    (+10,442)
    Spark Business      QBO  16,451.24   file  16,500    (ties)
    Chase Sapphire      QBO  15,706.84   file  16,000    (ties)
    PCB LOC             QBO 250,000.00   file 250,000    (ties)
    Chase Ink                 no such account   30,000

Three separate reasons: the cash position is deliberately net of checks in
transit and imminent payroll (the header note says so), credit-card figures are
live statement balances rather than posted GL entries, and "Credit Card - Chase
Ink" does not exist in the chart of accounts at all. Everything is also rounded.

On top of that, the forecast layer is judgment: the collection schedule, the
assumed monthly receipts, and which bills get paid in which week are decisions,
not query results.

So this module treats the snapshot as INPUT and owns the arithmetic and the
layout. `compare_actuals` puts the QBO/Aspire position beside the manual figures
so the adjustment is visible rather than invisible — which is the part that was
previously done by hand and is where transcription errors live.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import yaml

# Rows whose labels the source workbook uses verbatim. Kept as constants so the
# renderer and any future parser cannot drift apart.
ROW_AR = "AR Balance"
ROW_CASH = "Cash Position"
ROW_CARD_TOTAL = "Total Credit Cards"
ROW_BILLS_HEADER = "Bills to Pay Week:"
ROW_TOTAL = "Total"
ROW_PCT_HEADER = ("% AR", "Cum % AR", "Monthly")
ROW_CHECKS = "Assumed received Checks"
ROW_MONTHLY = "Assumed received Monthly"
ROW_SURPLUS = "Cash Surplus (Shortage)"
ROW_FUTURE = "Future Payments"


# -- model -----------------------------------------------------------------


@dataclass
class Bill:
    name: str
    amount: float


@dataclass
class Week:
    week: int
    start: str
    end: str
    bills: list[Bill] = field(default_factory=list)
    pct_ar: float = 0.0
    assumed_monthly: float = 0.0
    expected_surplus: float | None = None   # from the source file, for verification

    @property
    def total_bills(self) -> float:
        return round(sum(b.amount for b in self.bills), 2)


@dataclass
class CashFlow:
    as_of: str
    title: str
    tab_name: str
    ar_total: float
    ar_monthly: float
    ar_non_monthly: float
    cash_total: float
    cash_pcb: float
    cash_wf: float
    cash_note: str
    credit_cards: list[dict]
    credit_lines: list[dict]
    weeks: list[Week]
    future_payments: list[dict] = field(default_factory=list)

    # -- derived rows ------------------------------------------------------

    @property
    def total_credit_cards(self) -> float:
        return round(sum(c["balance"] for c in self.credit_cards), 2)

    def assumed_checks(self, week: Week) -> float:
        """pct_ar applied to the MONTHLY A/R balance, not total A/R.

        Confirmed on three weeks of the 2026-08-11 snapshot: 5% -> 14,750,
        10% -> 29,500, 15% -> 44,250, all against ar_monthly of 295,000.
        Against total A/R of 685,000 the figures would be 34,250 / 68,500 /
        102,750, which appear nowhere in the file.
        """
        return round(week.pct_ar * self.ar_monthly, 2)

    def schedule(self) -> list[dict]:
        """Each week with its derived figures and the running cash position."""
        rows = []
        running = self.cash_total
        cumulative_pct = 0.0
        for week in sorted(self.weeks, key=lambda w: w.week):
            checks = self.assumed_checks(week)
            cumulative_pct += week.pct_ar
            running = round(
                running + checks + week.assumed_monthly - week.total_bills, 2
            )
            rows.append({
                "week": week.week,
                "start": week.start,
                "end": week.end,
                "bills": [{"name": b.name, "amount": b.amount} for b in week.bills],
                "total_bills": week.total_bills,
                "pct_ar": week.pct_ar,
                "cum_pct_ar": round(cumulative_pct, 4),
                "assumed_checks": checks,
                "assumed_monthly": week.assumed_monthly,
                "surplus": running,
                "expected_surplus": week.expected_surplus,
            })
        return rows

    @property
    def pct_schedule_total(self) -> float:
        return round(sum(w.pct_ar for w in self.weeks), 4)

    def verify(self, tolerance: float = 0.51) -> list[str]:
        """Check the computed figures against the source file's own numbers.

        Returns a list of discrepancies, empty when everything reconciles. The
        default tolerance is half a dollar because the workbook is rounded to
        whole dollars.
        """
        problems: list[str] = []

        if abs(self.ar_monthly + self.ar_non_monthly - self.ar_total) > tolerance:
            problems.append(
                f"A/R split does not foot: {self.ar_monthly:,.0f} + "
                f"{self.ar_non_monthly:,.0f} != {self.ar_total:,.0f}"
            )
        if abs(self.cash_pcb + self.cash_wf - self.cash_total) > tolerance:
            problems.append(
                f"Cash split does not foot: {self.cash_pcb:,.0f} + "
                f"{self.cash_wf:,.0f} != {self.cash_total:,.0f}"
            )
        if abs(self.pct_schedule_total - 1.0) > 0.0001:
            problems.append(
                f"Collection schedule sums to {self.pct_schedule_total:.2%}, not 100%"
            )
        for row in self.schedule():
            expected = row["expected_surplus"]
            if expected is None:
                continue
            if abs(row["surplus"] - expected) > tolerance:
                problems.append(
                    f"week {row['week']}: computed surplus {row['surplus']:,.2f} "
                    f"!= file {expected:,.2f}"
                )
        return problems


# -- loading ---------------------------------------------------------------


def load(path: str | Path) -> CashFlow:
    raw = yaml.safe_load(Path(path).read_text())
    actuals = raw.get("actuals", {})
    weeks = [
        Week(
            week=w["week"], start=w["start"], end=w["end"],
            bills=[Bill(b["name"], float(b["amount"])) for b in w.get("bills", [])],
            pct_ar=float(w.get("pct_ar") or 0.0),
            assumed_monthly=float(w.get("assumed_monthly") or 0.0),
            expected_surplus=(None if w.get("expected_surplus") is None
                              else float(w["expected_surplus"])),
        )
        for w in raw.get("weeks", [])
    ]
    return CashFlow(
        as_of=str(raw["as_of"]),
        title=raw.get("title", "DKC Landscaping"),
        tab_name=raw.get("tab_name", str(raw["as_of"])),
        ar_total=float(actuals.get("ar_total", 0)),
        ar_monthly=float(actuals.get("ar_monthly", 0)),
        ar_non_monthly=float(actuals.get("ar_non_monthly", 0)),
        cash_total=float(actuals.get("cash_total", 0)),
        cash_pcb=float(actuals.get("cash_pcb", 0)),
        cash_wf=float(actuals.get("cash_wf", 0)),
        cash_note=actuals.get("cash_note", ""),
        credit_cards=raw.get("credit_cards", []),
        credit_lines=raw.get("credit_lines", []),
        weeks=weeks,
        future_payments=raw.get("future_payments", []),
    )


# -- actuals comparison ----------------------------------------------------

# Manual label -> QBO account name. Empty string means the manual line has no
# counterpart in the chart of accounts.
QBO_ACCOUNT_MAP = {
    "Credit Card - AMEX Gold": "American Express Gold",
    "Credit Card - Spark": "Credit Card - Capital One Spark",
    "Credit Card - Spark Business": "CapitalOneSparkBus",
    "Credit Card - Quicksilver": "Credit Card - Capital One",
    "Credit Card - Chase Freedom": "Credit Chase Freedom (7519)",
    "Credit Card - Chase Ink": "",          # not in the chart of accounts
    "Credit Card - Chase Sapphire": "Chase_Sapphire",
    "Amazon Amex": "Amazon Business Prime Card (1004) - 8",
    "WF LOC (Used/Available)": "WF - Line of Credit",
    "Penn Community Bank LOC (Used/Available)": "Penn Community Bank - New LOC",
}

CASH_ACCOUNT_MAP = {"cash_pcb": "Penn Community", "cash_wf": "Wells Fargo Checking-8896"}


def compare_actuals(cash_flow: CashFlow, qbo_balances: dict, aspire_ar: float | None):
    """Manual figures beside the QBO/Aspire position, with the delta.

    The deltas are expected and mostly explainable — cash is net of checks in
    transit, cards are live statement balances. Surfacing them makes the manual
    adjustment reviewable instead of buried.
    """
    rows = []

    def add(label, manual, qbo_name):
        derived = qbo_balances.get(qbo_name) if qbo_name else None
        rows.append({
            "label": label,
            "manual": manual,
            "qbo_account": qbo_name or None,
            "derived": derived,
            "delta": None if derived is None else round(manual - derived, 2),
        })

    rows.append({
        "label": ROW_AR, "manual": cash_flow.ar_total,
        "qbo_account": "Aspire open invoices", "derived": aspire_ar,
        "delta": None if aspire_ar is None else round(cash_flow.ar_total - aspire_ar, 2),
    })
    for key, qbo_name in CASH_ACCOUNT_MAP.items():
        add(key, getattr(cash_flow, key), qbo_name)
    for card in cash_flow.credit_cards:
        add(card["name"], card["balance"], QBO_ACCOUNT_MAP.get(card["name"], ""))
    for line in cash_flow.credit_lines:
        add(line["name"], line["used"], QBO_ACCOUNT_MAP.get(line["name"], ""))
    return rows


# -- rendering -------------------------------------------------------------


def _money(value: float) -> str:
    if value == 0:
        return "- 0"
    if value < 0:
        return f"({abs(value):,.0f})"
    return f"{value:,.0f}"


def format_report(cash_flow: CashFlow) -> str:
    """Text rendering in the workbook's row order."""
    out = [
        cash_flow.tab_name,
        f"\t{cash_flow.title}",
        f"\tAs of {cash_flow.as_of}",
        "",
        f"\t{ROW_AR}\t{_money(cash_flow.ar_total)}\tMonthly\t"
        f"{_money(cash_flow.ar_monthly)}\tNon-Monthly\t{_money(cash_flow.ar_non_monthly)}",
        f"\t{ROW_CASH}\t{_money(cash_flow.cash_total)}\tPCB\t"
        f"{_money(cash_flow.cash_pcb)}\tWF\t{_money(cash_flow.cash_wf)}\t{cash_flow.cash_note}",
    ]
    for card in cash_flow.credit_cards:
        out.append(f"\t{card['name']}\t{_money(card['balance'])}")
    out.append(f"\t{ROW_CARD_TOTAL}\t{_money(cash_flow.total_credit_cards)}")
    out.append("")
    for line in cash_flow.credit_lines:
        out.append(f"\t{line['name']}\t{_money(line['used'])}\t{_money(line['available'])}")
    out.append("")

    for row in cash_flow.schedule():
        out.append(
            f"\t{ROW_BILLS_HEADER}\t{row['start']}\t{row['end']}\tWeek:\t{row['week']}"
        )
        for bill in row["bills"]:
            out.append(f"\t{bill['name']}\t{_money(bill['amount'])}")
        out.append(f"\t{ROW_TOTAL}\t{_money(row['total_bills'])}")
        out.append("\t" + "\t".join(ROW_PCT_HEADER))
        out.append(
            f"\t{ROW_CHECKS}\t{_money(row['assumed_checks'])}\t"
            f"{row['pct_ar']:.0%}\t{row['cum_pct_ar']:.0%}"
        )
        out.append(f"\t{ROW_MONTHLY}\t{_money(row['assumed_monthly'])}")
        out.append(f"\t{ROW_SURPLUS}\t{_money(row['surplus'])}")

    if cash_flow.future_payments:
        out.append(f"\t{ROW_FUTURE}")
        for payment in cash_flow.future_payments:
            out.append(
                f"\t{payment['name']}\t{_money(payment['amount'])}\t{payment.get('due','')}"
            )
    return "\n".join(out)


def write_xlsx(cash_flow: CashFlow, path: str | Path) -> Path:
    """Write the workbook in the source layout: labels in column B, values in C+."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)

    book = Workbook()
    sheet = book.active
    sheet.title = cash_flow.tab_name[:31]

    bold = Font(bold=True)
    money = '#,##0;(#,##0);"- 0"'
    pct = "0%"

    def put(row, col, value, *, style=None, bold_it=False):
        cell = sheet.cell(row=row, column=col, value=value)
        if style:
            cell.number_format = style
        if bold_it:
            cell.font = bold
        return cell

    r = 1
    put(r, 1, cash_flow.tab_name, bold_it=True); r += 1
    put(r, 2, cash_flow.title, bold_it=True); r += 1
    put(r, 2, f"As of {cash_flow.as_of}"); r += 2

    put(r, 2, ROW_AR, bold_it=True)
    put(r, 3, cash_flow.ar_total, style=money)
    put(r, 4, "Monthly"); put(r, 5, cash_flow.ar_monthly, style=money)
    put(r, 6, "Non-Monthly"); put(r, 7, cash_flow.ar_non_monthly, style=money); r += 1

    put(r, 2, ROW_CASH, bold_it=True)
    put(r, 3, cash_flow.cash_total, style=money)
    put(r, 4, "PCB"); put(r, 5, cash_flow.cash_pcb, style=money)
    put(r, 6, "WF"); put(r, 7, cash_flow.cash_wf, style=money)
    put(r, 8, cash_flow.cash_note); r += 1

    for card in cash_flow.credit_cards:
        put(r, 2, card["name"]); put(r, 3, card["balance"], style=money); r += 1
    put(r, 2, ROW_CARD_TOTAL, bold_it=True)
    put(r, 3, cash_flow.total_credit_cards, style=money, bold_it=True); r += 2

    for line in cash_flow.credit_lines:
        put(r, 2, line["name"])
        put(r, 3, line["used"], style=money)
        put(r, 4, line["available"], style=money); r += 1
    r += 1

    for row in cash_flow.schedule():
        put(r, 2, ROW_BILLS_HEADER, bold_it=True)
        put(r, 3, row["start"]); put(r, 4, row["end"])
        put(r, 5, "Week:"); put(r, 6, row["week"]); r += 1
        for bill in row["bills"]:
            put(r, 2, bill["name"]); put(r, 3, bill["amount"], style=money); r += 1
        put(r, 2, ROW_TOTAL, bold_it=True)
        put(r, 3, row["total_bills"], style=money, bold_it=True); r += 1
        for offset, label in enumerate(ROW_PCT_HEADER):
            put(r, 2 + offset, label).alignment = Alignment(horizontal="center")
        r += 1
        put(r, 2, ROW_CHECKS); put(r, 3, row["assumed_checks"], style=money)
        put(r, 4, row["pct_ar"], style=pct); put(r, 5, row["cum_pct_ar"], style=pct); r += 1
        put(r, 2, ROW_MONTHLY); put(r, 3, row["assumed_monthly"], style=money); r += 1
        put(r, 2, ROW_SURPLUS, bold_it=True)
        put(r, 3, row["surplus"], style=money, bold_it=True); r += 1

    if cash_flow.future_payments:
        put(r, 2, ROW_FUTURE, bold_it=True); r += 1
        for payment in cash_flow.future_payments:
            put(r, 2, payment["name"])
            put(r, 3, payment["amount"], style=money)
            put(r, 4, payment.get("due", "")); r += 1

    sheet.column_dimensions["B"].width = 34
    for col in "CDEFGH":
        sheet.column_dimensions[col].width = 14
    sheet.column_dimensions["H"].width = 60

    book.save(path)
    return path
