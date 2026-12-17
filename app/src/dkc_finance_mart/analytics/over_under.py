"""Over/Under tie-out: Aspire earned-vs-invoiced against QBO's plug account.

Why this axis and not "revenue"
-------------------------------
Aspire's Accounting Sync is configured with Export Revenue Type = Earned, so the
monthly journal entry posts revenue recognised as work is performed, not revenue
invoiced. The difference is deliberately parked in the QBO account
"Over/Under Aspire" (-57,916.66 at 6/30/2026). Comparing QB revenue to Aspire
invoices is therefore a category error and can never tie. The quantity that CAN
tie is the movement in that plug account against Aspire's RevenueVariance rows.

Three-way, deliberately
-----------------------
    A  Aspire      sum(RevenueVariance.Adjustment) over the period
    B  QB balance  Over/Under Aspire at period end minus at period start
    C  QB detail   sum of JournalEntry lines hitting that account in the period

A vs B is the reconciliation. B vs C localises a break: if they disagree,
something other than the Aspire journal entry touched the account — a manual
adjustment, a reclass, a payment misapplied — and that is a different
investigation from a subledger disagreement. Two numbers would tell you only
that something is wrong.

Sign convention
---------------
QBO reports liability balances positive-when-credit, so period movement is
sum(credits - debits). Aspire's Adjustment sign convention is not documented in
the Swagger, so it is applied through config `aspire_adjustment_sign` and both
raw figures are always reported. VERIFY THIS ON FIRST RUN: if A and B are equal
in magnitude and opposite in sign, flip the config value.
"""

from __future__ import annotations

import calendar
import datetime as dt
from collections import defaultdict
from dataclasses import dataclass, field

from ..connectors.config import Settings, load_settings
from ..connectors.qbo.reports import account_balance

DEFAULT_TOLERANCE = 1.00


# -- pure helpers (unit tested, no network) --------------------------------


def month_bounds(period: str) -> tuple[str, str]:
    """'2026-01' -> ('2026-01-01', '2026-01-31')."""
    try:
        year, month = (int(x) for x in period.split("-"))
        last = calendar.monthrange(year, month)[1]
    except (ValueError, calendar.IllegalMonthError) as exc:
        raise ValueError(f"Period must be YYYY-MM, got {period!r}") from exc
    return f"{year:04d}-{month:02d}-01", f"{year:04d}-{month:02d}-{last:02d}"


def prior_day(date_str: str) -> str:
    """Opening balance is the closing balance of the day before the period."""
    d = dt.date.fromisoformat(date_str) - dt.timedelta(days=1)
    return d.isoformat()


def sum_journal_lines(journal_entries: list[dict], account_id: str) -> tuple[float, int]:
    """Net movement (credits - debits) on one account, and the line count.

    Liability presentation: a credit raises the reported balance. Lines for
    other accounts in the same entry are ignored.
    """
    total = 0.0
    lines = 0
    for entry in journal_entries:
        for line in entry.get("Line") or []:
            detail = line.get("JournalEntryLineDetail") or {}
            if (detail.get("AccountRef") or {}).get("value") != account_id:
                continue
            amount = float(line.get("Amount") or 0.0)
            posting = (detail.get("PostingType") or "").lower()
            total += amount if posting == "credit" else -amount
            lines += 1
    return round(total, 2), lines


@dataclass
class AspireSide:
    adjustment_raw: float
    earned_revenue: float
    invoice_revenue: float
    row_count: int
    by_division: dict[str, float] = field(default_factory=dict)

    @property
    def implied_adjustment(self) -> float:
        """Earned less invoiced, as a cross-check on Adjustment itself."""
        return round(self.earned_revenue - self.invoice_revenue, 2)


def summarize_aspire(rows: list[dict]) -> AspireSide:
    by_division: dict[str, float] = defaultdict(float)
    adjustment = earned = invoiced = 0.0
    for row in rows:
        value = float(row.get("Adjustment") or 0.0)
        adjustment += value
        earned += float(row.get("EarnedRevenue") or 0.0)
        invoiced += float(row.get("InvoiceRevenue") or 0.0)
        by_division[row.get("DivisionName") or "Unknown"] += value
    return AspireSide(
        adjustment_raw=round(adjustment, 2),
        earned_revenue=round(earned, 2),
        invoice_revenue=round(invoiced, 2),
        row_count=len(rows),
        by_division={k: round(v, 2) for k, v in sorted(by_division.items())},
    )


@dataclass
class TieOut:
    period: str
    start_date: str
    end_date: str
    account_name: str
    account_id: str | None

    aspire: AspireSide
    aspire_sign: int

    qb_balance_open: float
    qb_balance_close: float
    qb_journal_movement: float
    qb_journal_lines: int
    journal_entry_count: int

    tolerance: float = DEFAULT_TOLERANCE

    @property
    def aspire_adjustment(self) -> float:
        return round(self.aspire.adjustment_raw * self.aspire_sign, 2)

    @property
    def qb_movement(self) -> float:
        return round(self.qb_balance_close - self.qb_balance_open, 2)

    @property
    def variance(self) -> float:
        """The reconciliation result: QB movement less Aspire adjustment."""
        return round(self.qb_movement - self.aspire_adjustment, 2)

    @property
    def detail_gap(self) -> float:
        """QB balance movement not explained by journal entry lines."""
        return round(self.qb_movement - self.qb_journal_movement, 2)

    @property
    def passes(self) -> bool:
        return abs(self.variance) <= self.tolerance

    @property
    def sign_convention_suspect(self) -> bool:
        """True when the two sides look equal and opposite.

        Strong hint that `aspire_adjustment_sign` is set the wrong way, which
        would otherwise present as a variance of exactly twice the real figure.
        """
        a, b = self.aspire_adjustment, self.qb_movement
        if abs(a) < self.tolerance or abs(b) < self.tolerance:
            return False
        return abs(a + b) <= self.tolerance and (a > 0) != (b > 0)

    def as_dict(self) -> dict:
        return {
            "period": self.period,
            "start_date": self.start_date,
            "end_date": self.end_date,
            "account": self.account_name,
            "account_id": self.account_id,
            "aspire_rows": self.aspire.row_count,
            "aspire_adjustment_raw": self.aspire.adjustment_raw,
            "aspire_adjustment_signed": self.aspire_adjustment,
            "aspire_earned_revenue": self.aspire.earned_revenue,
            "aspire_invoice_revenue": self.aspire.invoice_revenue,
            "aspire_implied_adjustment": self.aspire.implied_adjustment,
            "aspire_by_division": self.aspire.by_division,
            "qb_balance_open": self.qb_balance_open,
            "qb_balance_close": self.qb_balance_close,
            "qb_movement": self.qb_movement,
            "qb_journal_movement": self.qb_journal_movement,
            "qb_journal_lines": self.qb_journal_lines,
            "qb_journal_entries": self.journal_entry_count,
            "variance": self.variance,
            "detail_gap": self.detail_gap,
            "tolerance": self.tolerance,
            "passes": self.passes,
            "sign_convention_suspect": self.sign_convention_suspect,
        }


# -- orchestration ---------------------------------------------------------


def run(
    period: str,
    qbo_client,
    aspire_client,
    settings: Settings | None = None,
    tolerance: float = DEFAULT_TOLERANCE,
) -> TieOut:
    settings = settings or load_settings()
    account_name = settings.account_name("over_under")
    start_date, end_date = month_bounds(period)

    account = qbo_client.find_account(account_name)
    account_id = (account or {}).get("Id")

    open_report = qbo_client.balance_sheet(prior_day(start_date))
    close_report = qbo_client.balance_sheet(end_date)
    qb_open = account_balance(open_report, account_name)
    qb_close = account_balance(close_report, account_name)

    entries = qbo_client.journal_entries(start_date, end_date)
    if account_id:
        journal_movement, journal_lines = sum_journal_lines(entries, account_id)
    else:
        # Without an id we cannot attribute lines; leave the detail leg unproven
        # rather than guessing by account name inside line details.
        journal_movement, journal_lines = 0.0, 0

    aspire = summarize_aspire(
        aspire_client.revenue_variances(start_date, end_date)
    )

    return TieOut(
        period=period,
        start_date=start_date,
        end_date=end_date,
        account_name=account_name,
        account_id=account_id,
        aspire=aspire,
        aspire_sign=settings.aspire_adjustment_sign,
        qb_balance_open=qb_open,
        qb_balance_close=qb_close,
        qb_journal_movement=journal_movement,
        qb_journal_lines=journal_lines,
        journal_entry_count=len(entries),
        tolerance=tolerance,
    )


def format_report(tie: TieOut) -> str:
    d = tie.as_dict()
    verdict = "PASS" if tie.passes else "VARIANCE"
    lines = [
        f"Over/Under tie-out — {tie.period}  [{verdict}]",
        f"  account: {tie.account_name} (id {tie.account_id or 'not found'})",
        f"  window : {tie.start_date} .. {tie.end_date}",
        "",
        "  Aspire (RevenueVariances)",
        f"    rows                 {tie.aspire.row_count:>14,}",
        f"    earned revenue       {tie.aspire.earned_revenue:>14,.2f}",
        f"    invoiced revenue     {tie.aspire.invoice_revenue:>14,.2f}",
        f"    earned - invoiced    {tie.aspire.implied_adjustment:>14,.2f}",
        f"    Adjustment (raw)     {tie.aspire.adjustment_raw:>14,.2f}",
        f"    Adjustment (signed)  {tie.aspire_adjustment:>14,.2f}  sign={tie.aspire_sign:+d}",
        "",
        "  QuickBooks",
        f"    balance {tie.start_date}  {tie.qb_balance_open:>14,.2f}",
        f"    balance {tie.end_date}  {tie.qb_balance_close:>14,.2f}",
        f"    movement             {tie.qb_movement:>14,.2f}",
        f"    from JE lines        {tie.qb_journal_movement:>14,.2f}"
        f"  ({tie.qb_journal_lines} lines in {tie.journal_entry_count} entries)",
        "",
        f"  VARIANCE             {tie.variance:>14,.2f}   tolerance {tie.tolerance:,.2f}",
    ]
    if abs(tie.detail_gap) > tie.tolerance:
        lines += [
            f"  UNEXPLAINED          {tie.detail_gap:>14,.2f}",
            "    Balance moved by more than the journal entries account for.",
            "    Something other than the Aspire posting hit this account.",
        ]
    if tie.sign_convention_suspect:
        lines += [
            "",
            "  ** Sides are equal and opposite. Set aspire_adjustment_sign to",
            f"     {-tie.aspire_sign:+d} in config/accounts.yml and re-run. **",
        ]
    if tie.aspire.by_division:
        lines += ["", "  Aspire adjustment by division"]
        for div, amount in sorted(tie.aspire.by_division.items(), key=lambda x: -abs(x[1])):
            lines.append(f"    {div:<28} {amount:>14,.2f}")
    return "\n".join(lines)
