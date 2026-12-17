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

import datetime as dt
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
    bold: bool = False   # typed emphasis in the workbook, e.g. a bill past due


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
    # Checks on hand not yet banked. The workbook added this input to the Cash
    # Position row in August 2026 (first seen on the 8.14.26 tab); None means a
    # snapshot from before, written in the older layout.
    cash_undeposited: float | None = None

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
                "bills": [{"name": b.name, "amount": b.amount, "bold": b.bold}
                          for b in week.bills],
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
        undeposited = self.cash_undeposited or 0.0
        if abs(self.cash_pcb + self.cash_wf + undeposited - self.cash_total) > tolerance:
            problems.append(
                f"Cash split does not foot: {self.cash_pcb:,.0f} + "
                f"{self.cash_wf:,.0f} + {undeposited:,.0f} != {self.cash_total:,.0f}"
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
            bills=[Bill(b["name"], float(b["amount"]), bool(b.get("bold")))
                   for b in w.get("bills", [])],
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
        cash_undeposited=(None if actuals.get("cash_undeposited") is None
                          else float(actuals["cash_undeposited"])),
    )


def dump(cash_flow: CashFlow, path: str | Path) -> Path:
    """Write a snapshot YAML that `load` reads back unchanged."""
    actuals = {
        "ar_total": cash_flow.ar_total,
        "ar_monthly": cash_flow.ar_monthly,
        "ar_non_monthly": cash_flow.ar_non_monthly,
        "cash_total": cash_flow.cash_total,
        "cash_pcb": cash_flow.cash_pcb,
        "cash_wf": cash_flow.cash_wf,
    }
    if cash_flow.cash_undeposited is not None:
        actuals["cash_undeposited"] = cash_flow.cash_undeposited
    actuals["cash_note"] = cash_flow.cash_note
    doc = {
        "as_of": cash_flow.as_of,
        "title": cash_flow.title,
        "tab_name": cash_flow.tab_name,
        "actuals": actuals,
        "credit_cards": cash_flow.credit_cards,
        "credit_lines": cash_flow.credit_lines,
        "weeks": [
            {
                "week": w.week, "start": w.start, "end": w.end,
                "bills": [{"name": b.name, "amount": b.amount, **({"bold": True} if b.bold else {})}
                          for b in w.bills],
                "pct_ar": w.pct_ar,
                "assumed_monthly": w.assumed_monthly,
                "expected_surplus": w.expected_surplus,
            }
            for w in cash_flow.weeks
        ],
        "future_payments": cash_flow.future_payments,
    }
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(doc, sort_keys=False, allow_unicode=True))
    return path


def load_xlsx(path: str | Path, tab: str | None = None) -> CashFlow:
    """Read one tab of a CashFlow_Weekly workbook into a snapshot.

    Located by the column-A labels rather than fixed rows, because the rows move:
    the number of bills changes every week. Figures come from Excel's cached
    values, so bills typed as sums (=5000+2000) read as their result and each
    week's Cash Surplus is available to `verify` as the file's own answer.
    """
    from openpyxl import load_workbook

    book = load_workbook(path, data_only=True)
    sheet = book[tab] if tab else book[book.sheetnames[0]]

    def num(value) -> float:
        return float(value) if isinstance(value, (int, float)) else 0.0

    def after(row: int, label: str):
        """The value in the cell to the right of `label` on this row."""
        for cell in sheet[row]:
            if isinstance(cell.value, str) and cell.value.strip() == label:
                return sheet.cell(row=row, column=cell.column + 1).value
        return None

    def short(value) -> str:
        date = value.date() if isinstance(value, dt.datetime) else value
        return f"{date.month}/{date.day}/{date:%y}"

    labels: dict[str, list[int]] = {}
    for row in sheet.iter_rows(min_col=1, max_col=1):
        cell = row[0]
        if isinstance(cell.value, str) and cell.value.strip():
            labels.setdefault(cell.value.strip(), []).append(cell.row)

    def first_row(label: str) -> int:
        if label not in labels:
            raise ValueError(f"{sheet.title!r} has no {label!r} row")
        return labels[label][0]

    def text(r: int, c: int) -> str:
        value = sheet.cell(row=r, column=c).value
        return value.strip() if isinstance(value, str) else ""

    as_of_text = str(sheet["A2"].value or "").replace("As of", "").strip()
    ar_row, cash_row = first_row(ROW_AR), first_row(ROW_CASH)
    cards_total = first_row(ROW_CARD_TOTAL)

    # The note is the last text cell on the cash row that is not a label.
    cash_labels = {"PCB", "WF", "Undeposited"}
    note = next((c.value for c in reversed(sheet[cash_row])
                 if isinstance(c.value, str) and c.value.strip()
                 and c.value.strip() not in cash_labels and c.column > 3), "")
    has_undeposited = any(c.value == "Undeposited" for c in sheet[cash_row])

    cards = [{"name": text(r, 1), "balance": num(sheet.cell(row=r, column=3).value)}
             for r in range(cash_row + 1, cards_total) if text(r, 1)]

    week_rows = labels.get(ROW_BILLS_HEADER, [])
    lines = [{"name": text(r, 1), "used": num(sheet.cell(row=r, column=3).value),
              "available": num(sheet.cell(row=r, column=4).value)}
             for r in range(cards_total + 1, week_rows[0] if week_rows else sheet.max_row + 1)
             if text(r, 1)]

    weeks: list[Week] = []
    for header in week_rows:
        total_row = next(t for t in labels[ROW_TOTAL] if t > header)
        checks = next(t for t in labels[ROW_CHECKS] if t > header)
        monthly = next(t for t in labels[ROW_MONTHLY] if t > header)
        surplus = next(t for t in labels[ROW_SURPLUS] if t > header)
        cached = sheet.cell(row=surplus, column=3).value
        weeks.append(Week(
            week=int(num(sheet.cell(row=header, column=5).value)) or len(weeks) + 1,
            start=short(sheet.cell(row=header, column=2).value),
            end=short(sheet.cell(row=header, column=3).value),
            bills=[Bill(text(b, 1), num(sheet.cell(row=b, column=3).value),
                        bool(sheet.cell(row=b, column=1).font.b))
                   for b in range(header + 1, total_row) if text(b, 1)],
            pct_ar=num(sheet.cell(row=checks, column=4).value),
            assumed_monthly=num(sheet.cell(row=monthly, column=3).value),
            expected_surplus=None if cached is None else num(cached),
        ))

    future = []
    if ROW_FUTURE in labels:
        for r in range(labels[ROW_FUTURE][0] + 1, sheet.max_row + 1):
            if not text(r, 1):
                continue
            payment = {"name": text(r, 1), "amount": num(sheet.cell(row=r, column=3).value)}
            due = sheet.cell(row=r, column=4).value
            if isinstance(due, (dt.date, dt.datetime)):
                payment["due"] = short(due)
            future.append(payment)

    return CashFlow(
        as_of=parse_date(as_of_text).isoformat(),
        title=str(sheet["A1"].value or "DKC Landscaping").strip(),
        tab_name=sheet.title,
        ar_total=num(sheet.cell(row=ar_row, column=3).value),
        ar_monthly=num(after(ar_row, "Monthly")),
        ar_non_monthly=num(after(ar_row, "Non-Monthly")),
        cash_total=num(sheet.cell(row=cash_row, column=3).value),
        cash_pcb=num(after(cash_row, "PCB")),
        cash_wf=num(after(cash_row, "WF")),
        cash_note=str(note).strip(),
        credit_cards=cards,
        credit_lines=lines,
        weeks=weeks,
        future_payments=future,
        cash_undeposited=num(after(cash_row, "Undeposited")) if has_undeposited else None,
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


# -- workbook --------------------------------------------------------------

# Taken from the 8.11.26 tab of CashFlow_Weekly_8.11.26.xlsx. Blue marks a typed
# input; black cells are formulas. Keeping that distinction is the point of
# writing formulas at all: whoever edits a bill or a percentage in Excel gets
# the totals and the running surplus recomputed, exactly as in the original.
INPUT_BLUE = "FF0070C0"
FMT_MONEY = '_(* #,##0_);_(* \\(#,##0\\);_(* "-"??_);_(@_)'
FMT_CENTS = '_(* #,##0.00_);_(* \\(#,##0.00\\);_(* "-"??_);_(@_)'
FMT_PCT = "0%"
FMT_WEEK_DATE = "m/d/yy;@"
FMT_DUE_DATE = "mm-dd-yy"
COLUMN_WIDTHS = {"A": 49.140625, "B": 8.7109375, "C": 11.140625,
                 "D": 10.5703125, "E": 9.5703125, "F": 10.5703125}

# Rows fixed by the source layout. Everything below FIRST_WEEK_ROW flows.
ROW_TITLE, ROW_AS_OF, ROW_AR_LINE, ROW_CASH_LINE, FIRST_CARD_ROW = 1, 2, 5, 6, 7


def parse_date(text: str) -> dt.date:
    """'8/10/26', '9/30/26' or '2026-08-10' -> date."""
    text = str(text).strip()
    for fmt in ("%m/%d/%y", "%m/%d/%Y", "%Y-%m-%d"):
        try:
            return dt.datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"Unrecognised date {text!r}")


def tab_label(date: dt.date) -> str:
    """The workbook's tab naming: 2026-08-11 -> '8.11.26'."""
    return f"{date.month}.{date.day}.{date:%y}"


def write_sheet(sheet, cash_flow: CashFlow, notes: dict[str, str] | None = None) -> None:
    """Lay one snapshot out on `sheet` in the source workbook's exact layout.

    `notes` attaches a cell comment to an input, keyed by the input's role:
    "ar_monthly", "ar_non_monthly", "cash_pcb", "cash_wf", or a card or credit
    line name. Used to say where a figure came from when it was not typed.
    """
    from openpyxl.comments import Comment
    from openpyxl.styles import Border, Font, Side

    notes = notes or {}
    bold = Font(name="Calibri", size=11, bold=True)
    blue = Font(name="Calibri", size=11, color=INPUT_BLUE)
    underline = Border(bottom=Side(style="thin"))

    def put(ref, value, fmt=None, font=None, border=None, note_key=None):
        cell = sheet[ref]
        cell.value = value
        if fmt:
            cell.number_format = fmt
        if font:
            cell.font = font
        if border:
            cell.border = border
        if note_key and notes.get(note_key):
            cell.comment = Comment(notes[note_key], "dkc-finance-mart")
        return cell

    as_of = parse_date(cash_flow.as_of)
    put("A1", cash_flow.title, font=bold)
    put("A2", f"As of {as_of.month}/{as_of.day}/{as_of.year}", font=bold)

    put("A5", ROW_AR, font=bold)
    put("C5", "=+E5+G5", FMT_MONEY)
    put("D5", "Monthly", FMT_MONEY)
    put("E5", cash_flow.ar_monthly, FMT_MONEY, blue, note_key="ar_monthly")
    put("F5", "Non-Monthly")
    put("G5", cash_flow.ar_non_monthly, FMT_MONEY, blue, note_key="ar_non_monthly")
    # From August 2026 the Cash Position row gained an Undeposited input in H:I,
    # which pushed the note and the stray "Week #" label out to column J.
    newer = cash_flow.cash_undeposited is not None
    note_col = "J" if newer else "H"
    put(f"{note_col}5", "Week #")

    put("A6", ROW_CASH, font=bold)
    put("C6", "=E6+G6+I6" if newer else "=E6+G6", FMT_MONEY)
    put("D6", "PCB")
    put("E6", cash_flow.cash_pcb, FMT_MONEY, blue, note_key="cash_pcb")
    put("F6", "WF")
    put("G6", cash_flow.cash_wf, FMT_MONEY, blue, note_key="cash_wf")
    if newer:
        put("H6", "Undeposited")
        put("I6", cash_flow.cash_undeposited, FMT_MONEY, blue, note_key="cash_undeposited")
    put(f"{note_col}6", cash_flow.cash_note)

    r = FIRST_CARD_ROW
    for i, card in enumerate(cash_flow.credit_cards):
        last = i == len(cash_flow.credit_cards) - 1
        put(f"A{r}", card["name"], font=bold)
        put(f"C{r}", card["balance"], FMT_MONEY, blue,
            underline if last else None, note_key=card["name"])
        r += 1
    put(f"A{r}", ROW_CARD_TOTAL, font=bold)
    put(f"C{r}", f"=SUM(C{FIRST_CARD_ROW}:C{r - 1})" if cash_flow.credit_cards else 0,
        FMT_MONEY, bold)
    r += 2

    for line in cash_flow.credit_lines:
        limit = round(line["used"] + line["available"], 2)
        put(f"A{r}", line["name"], font=bold)
        put(f"C{r}", line["used"], FMT_MONEY, blue, note_key=line["name"])
        limit_text = f"{limit:.0f}" if limit == int(limit) else f"{limit:.2f}"
        put(f"D{r}", f"={limit_text}-C{r}", FMT_MONEY)
        r += 1
    r += 3

    prev = None   # (header row, surplus row) of the previous week
    for row in cash_flow.schedule():
        start = parse_date(row["start"])
        header = r
        put(f"A{r}", ROW_BILLS_HEADER, font=bold)
        # Contiguous weeks chain their dates by formula, as the source does, so
        # changing the first week's date in Excel moves the whole schedule.
        if prev and start == prev_end + dt.timedelta(days=1):
            put(f"B{r}", f"=C{prev[0]}+1", FMT_WEEK_DATE, bold)
        else:
            put(f"B{r}", dt.datetime.combine(start, dt.time()), FMT_WEEK_DATE, bold)
        put(f"C{r}", f"=B{r}+6", FMT_WEEK_DATE, bold)
        put(f"D{r}", "Week:", FMT_MONEY, bold)
        put(f"E{r}", f"=E{prev[0]}+1" if prev else f"={row['week']}", font=bold)
        prev_end = parse_date(row["end"])
        r += 1

        first_bill = r
        for i, bill in enumerate(row["bills"]):
            last = i == len(row["bills"]) - 1
            put(f"A{r}", bill["name"], font=bold if bill.get("bold") else None)
            put(f"C{r}", bill["amount"], FMT_MONEY, blue, underline if last else None)
            r += 1
        total_row = r
        put(f"A{r}", ROW_TOTAL, font=bold)
        put(f"C{r}", f"=SUM(C{first_bill}:C{r - 1})" if row["bills"] else 0, FMT_MONEY, bold)
        r += 1

        put(f"D{r}", ROW_PCT_HEADER[0], FMT_MONEY, border=underline)
        put(f"E{r}", ROW_PCT_HEADER[1], border=underline)
        put(f"F{r}", ROW_PCT_HEADER[2], border=underline)
        r += 1

        checks_row = r
        put(f"A{r}", ROW_CHECKS)
        put(f"C{r}", f"=$E$5*D{r}", FMT_MONEY)
        put(f"D{r}", row["pct_ar"], FMT_PCT, blue)
        put(f"E{r}", f"=D{r}+E{prev[1] - 2}" if prev else f"=D{r}", FMT_PCT)
        r += 1
        put(f"A{r}", ROW_MONTHLY)
        put(f"C{r}", row["assumed_monthly"], FMT_MONEY, blue)
        r += 1

        opening = f"C{prev[1]}" if prev else "C6"
        put(f"A{r}", ROW_SURPLUS, font=bold)
        put(f"C{r}", f"={opening}-C{total_row}+C{checks_row}+C{checks_row + 1}",
            FMT_MONEY, bold)
        prev = (header, r)
        r += 2

    if cash_flow.future_payments:
        r -= 1   # the source puts Future Payments directly under the last week
        put(f"A{r}", ROW_FUTURE)
        r += 1
        for payment in cash_flow.future_payments:
            put(f"A{r}", payment["name"])
            put(f"C{r}", payment["amount"], FMT_MONEY, blue)
            if payment.get("due"):
                due = parse_date(payment["due"])
                put(f"D{r}", dt.datetime.combine(due, dt.time()), FMT_DUE_DATE, bold)
            r += 1

    for col, width in COLUMN_WIDTHS.items():
        sheet.column_dimensions[col].width = width
    if newer:
        sheet.column_dimensions["H"].width = 14.0


def write_xlsx(cash_flow: CashFlow, path: str | Path) -> Path:
    """Write a one-tab workbook in the CashFlow_Weekly_*.xlsx layout."""
    from openpyxl import Workbook

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    book = Workbook()
    sheet = book.active
    sheet.title = cash_flow.tab_name[:31]
    write_sheet(sheet, cash_flow)
    book.save(path)
    return path
