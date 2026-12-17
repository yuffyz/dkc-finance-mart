"""Weekly cash reconciliation: Aspire deposits against QBO bank activity.

What this answers
-----------------
`cash-flow` is a forecast: it says what the week SHOULD look like. This module
says what the week DID look like, and whether the two systems agree about it.
It runs on one Monday-to-Sunday week, the same weeks the forecast snapshots use.

Three legs, same shape as the other extracts
-------------------------------------------
    A  Aspire   BankDeposits dated in the week
    B  QBO      Deposit transactions dated in the week
    C  QBO      bank balance movement against the GeneralLedger lines behind it

A vs B is the reconciliation, and it is matched deposit by deposit rather than
on totals. Aspire sends each BankDeposit to QuickBooks as one Deposit, so every
Aspire deposit should have a QBO twin of the same amount. Matching one-to-one
separates the three things a total would blur together:

    missing in QBO   an Aspire deposit that was sent and never landed — the break
    timing           a twin exists, dated across the week boundary — explained
    QBO only         a deposit with no Aspire origin — loan proceeds, legacy
                     customers, refunds. Not a break, but it is cash the Aspire
                     side cannot see, so it is listed for review.

An Aspire deposit with no DateSentToAccounting cannot be in QBO yet. It is
reported as pending, not missing — the same "cannot tell yet" distinction the
A/R extracts make for an unposted month-end export.

C is a control on the QBO side alone: opening balance plus every ledger line
must equal the closing balance. A gap means the ledger read is incomplete (an
account filter, a sub-account, a report-parse problem), and every other figure
drawn from those lines — the forecast comparison above all — is then suspect.

Forecast vs actual
------------------
Given the forecast snapshot that covers the week, the actual receipts and
disbursements are set beside the planned collections and bills. Transfers
between the configured bank accounts are excluded from both sides: they move
cash, they do not create or spend it. This leg is informational and never fails
the run — a forecast miss is a planning signal, not a reconciliation break.
"""

from __future__ import annotations

import datetime as dt
from collections import defaultdict
from dataclasses import dataclass, field, replace

from ..connectors.config import Settings, load_settings
from ..connectors.qbo.reports import LedgerLine, account_balance, iter_data_rows, iter_ledger_lines
from .ar_rollforward import _is_non_cash
from .over_under import prior_day

DEFAULT_TOLERANCE = 1.00

# How far apart the two systems may date the same deposit. Aspire sends on the
# deposit date as a rule; the slack covers a deposit re-dated in QBO on entry.
DEFAULT_MATCH_DAYS = 3

# Ledger transaction types that are money coming in from customers.
RECEIPT_TXN_TYPES = {"Deposit", "Payment", "Sales Receipt"}


# -- pure helpers (unit tested, no network) --------------------------------


def balances_by_name(report: dict) -> dict[str, float]:
    """Every Data row of a balance sheet by account name, repeats summed."""
    totals: dict[str, float] = defaultdict(float)
    for row in iter_data_rows(report):
        totals[row.account_name] += row.amount
    return {k: round(v, 2) for k, v in totals.items()}


def week_bounds(week_start: str) -> tuple[str, str]:
    """'2026-09-21' -> ('2026-09-21', '2026-09-27')."""
    try:
        start = dt.date.fromisoformat(week_start)
    except ValueError as exc:
        raise ValueError(f"Week start must be YYYY-MM-DD, got {week_start!r}") from exc
    return start.isoformat(), (start + dt.timedelta(days=6)).isoformat()


def last_completed_week(today: dt.date) -> str:
    """Monday of the most recent Monday-to-Sunday week that has fully ended.

    On a Monday that is the week ending yesterday, which is when a weekly
    schedule would run.
    """
    this_monday = today - dt.timedelta(days=today.weekday())
    return (this_monday - dt.timedelta(days=7)).isoformat()


def _shift(date_str: str, days: int) -> str:
    return (dt.date.fromisoformat(date_str) + dt.timedelta(days=days)).isoformat()


def _days_between(a: str, b: str) -> int:
    return abs((dt.date.fromisoformat(a) - dt.date.fromisoformat(b)).days)


@dataclass(frozen=True)
class Deposit:
    source: str            # "aspire" | "qbo"
    id: str
    date: str
    amount: float
    account: str = ""      # QBO: the bank account; Aspire: the branch
    sent: bool = True      # Aspire only: has it been sent to accounting?
    status: str = ""
    # QBO only: the Aspire BankDepositID these lines came from, if they say so.
    aspire_id: str = ""


def aspire_deposits(rows: list[dict]) -> list[Deposit]:
    return [
        Deposit(
            source="aspire",
            id=str(row.get("BankDepositID")),
            date=str(row.get("DepositDate") or "")[:10],
            amount=round(float(row.get("DepositAmount") or 0.0), 2),
            account=row.get("BranchName") or "",
            sent=bool(row.get("DateSentToAccounting")),
            status=row.get("DepositStatus") or "",
        )
        for row in rows
        if row.get("DepositDate")
    ]


def qbo_deposits(rows: list[dict]) -> list[Deposit]:
    """QBO deposits, split by the Aspire deposit each line came from.

    One QBO bank deposit routinely batches several Aspire deposits — 133070 on
    2026-09-25 carried Aspire 1469, 1470, 1471 and 1472 plus three payments
    entered in QBO directly. The Aspire sync stamps each line it creates with
    the Aspire BankDepositID in DepositLineDetail.CheckNum, so lines are grouped
    by that id and the unstamped remainder becomes one more item. Totals are
    unchanged: the pieces of a deposit always sum to its TotalAmt.
    """
    out: list[Deposit] = []
    for row in rows:
        if not row.get("TxnDate"):
            continue
        base = dict(
            source="qbo",
            id=str(row.get("Id")),
            date=str(row.get("TxnDate"))[:10],
            account=(row.get("DepositToAccountRef") or {}).get("name") or "",
        )
        lines = row.get("Line") or []
        if not lines:
            out.append(Deposit(amount=round(float(row.get("TotalAmt") or 0.0), 2), **base))
            continue
        stamped: dict[str, float] = defaultdict(float)
        rest, has_rest = 0.0, False
        for line in lines:
            amount = float(line.get("Amount") or 0.0)
            ref = str((line.get("DepositLineDetail") or {}).get("CheckNum") or "").strip()
            if ref:
                stamped[ref] += amount
            else:
                rest += amount
                has_rest = True
        for ref, amount in stamped.items():
            out.append(Deposit(amount=round(amount, 2), aspire_id=ref, **base))
        if has_rest and abs(rest) >= 0.005:
            out.append(Deposit(amount=round(rest, 2), **base))
    return out


def match_deposits(
    aspire: list[Deposit],
    qbo: list[Deposit],
    match_days: int = DEFAULT_MATCH_DAYS,
) -> tuple[list[tuple[Deposit, Deposit]], list[Deposit], list[Deposit]]:
    """Pair each Aspire deposit with its QBO counterpart.

    Returns (matches, unmatched_aspire, unmatched_qbo).

    First by id: QBO lines stamped with an Aspire BankDepositID belong to that
    deposit whatever their amount or date, and are paired even when the amounts
    disagree — that disagreement is then a finding (see
    DepositTie.amount_differences), not a reason to look elsewhere. Lines
    stamped across two QBO deposits are combined.

    Then by amount, for Aspire deposits nothing is stamped with: an unstamped
    QBO item of exactly the same amount, nearest date first. Amounts must agree
    to the cent — a deposit is a single bank figure, so any difference is a
    different deposit, not a rounding.
    """
    aspire_ids = {d.id for d in aspire}
    stamped: dict[str, list[Deposit]] = defaultdict(list)
    for q in qbo:
        if q.aspire_id and q.aspire_id in aspire_ids:
            stamped[q.aspire_id].append(q)
    remaining = sorted(
        (q for q in qbo if not (q.aspire_id and q.aspire_id in aspire_ids)),
        key=lambda d: (d.date, d.id),
    )
    matches: list[tuple[Deposit, Deposit]] = []
    unmatched: list[Deposit] = []

    for deposit in sorted(aspire, key=lambda d: (d.date, d.id)):
        pieces = stamped.get(deposit.id)
        if pieces:
            first = pieces[0]
            combined = first if len(pieces) == 1 else replace(
                first,
                id="+".join(p.id for p in pieces),
                amount=round(sum(p.amount for p in pieces), 2),
            )
            matches.append((deposit, combined))
            continue
        candidates = [
            q for q in remaining
            if not q.aspire_id
            and abs(q.amount - deposit.amount) < 0.005
            and _days_between(q.date, deposit.date) <= match_days
        ]
        if not candidates:
            unmatched.append(deposit)
            continue
        best = min(candidates, key=lambda q: _days_between(q.date, deposit.date))
        remaining.remove(best)
        matches.append((deposit, best))

    return matches, unmatched, remaining


@dataclass
class DepositTie:
    start_date: str
    end_date: str
    matches: list[tuple[Deposit, Deposit]]
    unmatched_aspire: list[Deposit]
    unmatched_qbo: list[Deposit]
    all_aspire: list[Deposit]
    all_qbo: list[Deposit]

    def _in_week(self, deposit: Deposit) -> bool:
        return self.start_date <= deposit.date <= self.end_date

    @property
    def aspire_total(self) -> float:
        return round(sum(d.amount for d in self.all_aspire if self._in_week(d)), 2)

    @property
    def qbo_total(self) -> float:
        return round(sum(d.amount for d in self.all_qbo if self._in_week(d)), 2)

    @property
    def difference(self) -> float:
        return round(self.aspire_total - self.qbo_total, 2)

    @property
    def timing(self) -> list[tuple[Deposit, Deposit]]:
        """Matched pairs dated on opposite sides of the week boundary."""
        return [(a, q) for a, q in self.matches if self._in_week(a) != self._in_week(q)]

    @property
    def amount_differences(self) -> list[tuple[Deposit, Deposit]]:
        """Paired by Aspire id, but QBO holds a different amount. A break."""
        return [(a, q) for a, q in self.matches
                if self._in_week(a) and abs(a.amount - q.amount) >= 0.005]

    @property
    def difference_total(self) -> float:
        return round(sum(a.amount - q.amount for a, q in self.amount_differences), 2)

    @property
    def missing_in_qbo(self) -> list[Deposit]:
        """Sent to accounting, in this week, and no QBO twin. The break."""
        return [d for d in self.unmatched_aspire if self._in_week(d) and d.sent]

    @property
    def pending(self) -> list[Deposit]:
        """In this week but not yet sent to accounting; cannot be in QBO."""
        return [d for d in self.unmatched_aspire if self._in_week(d) and not d.sent]

    @property
    def qbo_only(self) -> list[Deposit]:
        return [d for d in self.unmatched_qbo if self._in_week(d)]

    @property
    def missing_total(self) -> float:
        return round(sum(d.amount for d in self.missing_in_qbo), 2)

    @property
    def pending_total(self) -> float:
        return round(sum(d.amount for d in self.pending), 2)

    @property
    def qbo_only_total(self) -> float:
        return round(sum(d.amount for d in self.qbo_only), 2)

    @property
    def matched_in_week(self) -> int:
        return sum(1 for a, _ in self.matches if self._in_week(a))

    @property
    def qbo_by_account(self) -> dict[str, float]:
        totals: dict[str, float] = defaultdict(float)
        for deposit in self.all_qbo:
            if self._in_week(deposit):
                totals[deposit.account or "Unknown"] += deposit.amount
        return {k: round(v, 2) for k, v in sorted(totals.items())}


@dataclass
class ReceiptSummary:
    """Aspire cash payments received in the week, and what is still undeposited.

    A payment is undeposited until it is batched into a BankDeposit. A growing
    undeposited balance means cash is on hand, or checks are in a drawer, and is
    not yet anywhere the bank or QuickBooks can see.
    """

    cash_total: float
    cash_count: int
    non_cash_total: float
    undeposited: list[dict] = field(default_factory=list)

    @property
    def undeposited_total(self) -> float:
        return round(sum(float(p.get("PaymentAmount") or 0.0) for p in self.undeposited), 2)


def summarize_receipts(payments: list[dict]) -> ReceiptSummary:
    cash = non_cash = 0.0
    count = 0
    undeposited = []
    for payment in payments:
        amount = float(payment.get("PaymentAmount") or 0.0)
        if _is_non_cash(payment.get("PaymentType") or ""):
            non_cash += amount
            continue
        cash += amount
        count += 1
        if not payment.get("BankDepositID"):
            undeposited.append(payment)
    return ReceiptSummary(
        cash_total=round(cash, 2),
        cash_count=count,
        non_cash_total=round(non_cash, 2),
        undeposited=undeposited,
    )


# Payment types that are paper in someone's hand until banked. Card and EFT
# payments without a deposit are processor settlements in flight, not checks on
# hand; the workbook's Undeposited line has never counted them.
ON_HAND_PAYMENT_TYPES = {"check", "cash"}


def split_undeposited(
    payments: list[dict], as_of: str, max_age_days: int = 30
) -> tuple[float, list[dict]]:
    """Checks and cash in Aspire not yet in a bank deposit, split by age.

    Returns (on_hand, stale). On hand is what the workbook's Undeposited line
    means: received in the `max_age_days` up to `as_of` and not banked yet.
    Anything older is not on hand — on 2026-09-28 the four such payments dated
    from April to July, 6,145.00 in all, 4,900.00 of it cash. They were banked
    outside Aspire or never banked, and either way need a person, so they are
    returned for listing instead of being folded into the cash position.
    Payments dated after `as_of` are ignored: Aspire only knows current state.
    """
    cutoff = (dt.date.fromisoformat(as_of) - dt.timedelta(days=max_age_days)).isoformat()
    on_hand = 0.0
    stale = []
    for payment in payments:
        if payment.get("BankDepositID"):
            continue
        if (payment.get("PaymentType") or "").strip().lower() not in ON_HAND_PAYMENT_TYPES:
            continue
        date = str(payment.get("PaymentDate") or "")[:10]
        if not date or date > as_of:
            continue
        if date >= cutoff:
            on_hand += float(payment.get("PaymentAmount") or 0.0)
        else:
            stale.append(payment)
    return round(on_hand, 2), sorted(stale, key=lambda p: str(p.get("PaymentDate")))


@dataclass
class BankRoll:
    account_name: str
    account_id: str | None
    open: float
    close: float
    lines: list[LedgerLine]
    tolerance: float = DEFAULT_TOLERANCE

    @property
    def movement(self) -> float:
        return round(self.close - self.open, 2)

    @property
    def line_total(self) -> float:
        return round(sum(line.amount for line in self.lines), 2)

    @property
    def gap(self) -> float:
        """Balance movement the ledger lines do not account for."""
        return round(self.movement - self.line_total, 2)

    @property
    def passes(self) -> bool:
        return abs(self.gap) <= self.tolerance

    def by_txn_type(self) -> dict[str, tuple[float, float]]:
        """{txn type: (money in, money out)}; money out is negative."""
        flows: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0])
        for line in self.lines:
            flows[line.txn_type or "Unknown"][0 if line.amount >= 0 else 1] += line.amount
        return {k: (round(v[0], 2), round(v[1], 2)) for k, v in sorted(flows.items())}


def group_by_account(lines: list[LedgerLine]) -> dict[str, list[LedgerLine]]:
    """Group GeneralLedger lines by the id of the account section they sit in.

    Lines under any other section — a sub-account the filter pulled in — stay
    under their own id, so the parent's roll shows a gap rather than silently
    absorbing them.
    """
    grouped: dict[str, list[LedgerLine]] = defaultdict(list)
    for line in lines:
        grouped[line.account_id or line.account_name].append(line)
    return grouped


def classify_lines(rolls: list[BankRoll]) -> dict[str, list[LedgerLine]]:
    """Split the week's bank lines into receipts, disbursements, other money in,
    and internal transfers.

    A transfer is internal when the ledger's split account is another of the
    configured bank accounts: it moves cash between them without creating or
    spending any, and both of its legs are in scope, so it nets to zero.
    """
    bank_names = {roll.account_name for roll in rolls}
    groups: dict[str, list[LedgerLine]] = {
        "receipts": [], "disbursements": [], "other_in": [], "internal": [],
    }
    for roll in rolls:
        for line in roll.lines:
            if line.split_account in bank_names:
                groups["internal"].append(line)
            elif line.amount < 0:
                groups["disbursements"].append(line)
            elif line.txn_type in RECEIPT_TXN_TYPES:
                groups["receipts"].append(line)
            else:
                groups["other_in"].append(line)
    return groups


def disbursements_by_payee(rolls: list[BankRoll]) -> list[tuple[str, float]]:
    """Money out grouped by payee, largest first, as positive amounts.

    Lines with no payee are grouped under their transaction type, so a payroll
    run or a bank fee still appears as one recognisable line.
    """
    totals: dict[str, float] = defaultdict(float)
    for line in classify_lines(rolls)["disbursements"]:
        totals[line.name or line.txn_type or "Unknown"] -= line.amount
    return sorted(((k, round(v, 2)) for k, v in totals.items()), key=lambda kv: -kv[1])


def forecast_vs_actual(cash_flow, week_start: str, rolls: list[BankRoll]) -> dict | None:
    """The forecast week that starts on `week_start`, beside what happened.

    Returns None when the snapshot has no such week. Transfers between the
    configured bank accounts are dropped: they are identified by the ledger's
    split account being one of those same accounts.
    """
    target = dt.date.fromisoformat(week_start)
    planned = next(
        (row for row in cash_flow.schedule()
         if dt.datetime.strptime(row["start"], "%m/%d/%y").date() == target),
        None,
    )
    if planned is None:
        return None

    groups = classify_lines(rolls)
    receipts = sum(line.amount for line in groups["receipts"])
    disbursements = -sum(line.amount for line in groups["disbursements"])
    other_in = sum(line.amount for line in groups["other_in"])
    internal = sum(line.amount for line in groups["internal"])

    forecast_receipts = round(planned["assumed_checks"] + planned["assumed_monthly"], 2)
    forecast_bills = planned["total_bills"]
    actual_net = round(receipts + other_in - disbursements, 2)
    forecast_net = round(forecast_receipts - forecast_bills, 2)
    return {
        "snapshot_as_of": cash_flow.as_of,
        "week": planned["week"],
        "forecast_receipts": forecast_receipts,
        "actual_receipts": round(receipts, 2),
        "receipts_variance": round(receipts - forecast_receipts, 2),
        "actual_other_inflows": round(other_in, 2),
        "forecast_bills": forecast_bills,
        "actual_disbursements": round(disbursements, 2),
        "disbursements_variance": round(disbursements - forecast_bills, 2),
        "forecast_net": forecast_net,
        "actual_net": actual_net,
        "net_variance": round(actual_net - forecast_net, 2),
        # Should be ~0: both legs of an internal transfer are in scope.
        "internal_transfers_net": round(internal, 2),
        "planned_bills": planned["bills"],
    }


# -- result ----------------------------------------------------------------


@dataclass
class WeeklyCashRecon:
    start_date: str
    end_date: str
    deposits: DepositTie
    receipts: ReceiptSummary
    rolls: list[BankRoll]
    forecast: dict | None = None
    tolerance: float = DEFAULT_TOLERANCE
    match_days: int = DEFAULT_MATCH_DAYS
    # Every account on the week-end balance sheet, for the workbook header.
    closing_balances: dict[str, float] = field(default_factory=dict)

    @property
    def deposits_tie(self) -> bool:
        return (abs(self.deposits.missing_total) <= self.tolerance
                and abs(self.deposits.difference_total) <= self.tolerance)

    @property
    def bank_rolls_tie(self) -> bool:
        return all(roll.passes for roll in self.rolls)

    @property
    def passes(self) -> bool:
        return self.deposits_tie and self.bank_rolls_tie

    @property
    def has_pending(self) -> bool:
        return bool(self.deposits.pending)

    def as_dict(self) -> dict:
        def dep(d: Deposit) -> dict:
            return {"id": d.id, "date": d.date, "amount": d.amount,
                    "account": d.account, "sent": d.sent, "status": d.status}

        tie = self.deposits
        return {
            "start_date": self.start_date,
            "end_date": self.end_date,
            "tolerance": self.tolerance,
            "match_days": self.match_days,
            "passes": self.passes,
            "deposits": {
                "aspire_total": tie.aspire_total,
                "qbo_total": tie.qbo_total,
                "difference": tie.difference,
                "matched": tie.matched_in_week,
                "qbo_by_account": tie.qbo_by_account,
                "missing_in_qbo": [dep(d) for d in tie.missing_in_qbo],
                "missing_total": tie.missing_total,
                "amount_differences": [{"aspire": dep(a), "qbo": dep(q)}
                                       for a, q in tie.amount_differences],
                "difference_total": tie.difference_total,
                "pending": [dep(d) for d in tie.pending],
                "pending_total": tie.pending_total,
                "qbo_only": [dep(d) for d in tie.qbo_only],
                "qbo_only_total": tie.qbo_only_total,
                "timing": [{"aspire": dep(a), "qbo": dep(q)} for a, q in tie.timing],
                "passes": self.deposits_tie,
            },
            "receipts": {
                "cash_total": self.receipts.cash_total,
                "cash_count": self.receipts.cash_count,
                "non_cash_total": self.receipts.non_cash_total,
                "undeposited_total": self.receipts.undeposited_total,
                "undeposited_count": len(self.receipts.undeposited),
            },
            "bank_rolls": [
                {
                    "account": roll.account_name,
                    "account_id": roll.account_id,
                    "open": roll.open,
                    "close": roll.close,
                    "movement": roll.movement,
                    "line_total": roll.line_total,
                    "line_count": len(roll.lines),
                    "gap": roll.gap,
                    "by_txn_type": {k: {"in": v[0], "out": v[1]}
                                    for k, v in roll.by_txn_type().items()},
                    "passes": roll.passes,
                }
                for roll in self.rolls
            ],
            "forecast": self.forecast,
        }


# -- orchestration ---------------------------------------------------------


def run(
    week_start: str,
    qbo_client,
    aspire_client,
    settings: Settings | None = None,
    tolerance: float = DEFAULT_TOLERANCE,
    match_days: int = DEFAULT_MATCH_DAYS,
    cash_flow=None,
) -> WeeklyCashRecon:
    settings = settings or load_settings()
    start_date, end_date = week_bounds(week_start)
    bank_names = settings.account_name("bank")

    # Deposits: read both sides with the matching slack on either end, so a
    # twin dated just outside the week is found and reported as timing.
    pad_start, pad_end = _shift(start_date, -match_days), _shift(end_date, match_days)
    aspire = aspire_deposits(aspire_client.bank_deposits(pad_start, pad_end))
    qbo = qbo_deposits(qbo_client.deposits(pad_start, pad_end))
    # A QBO line in the week stamped with an Aspire deposit dated outside the
    # padded window (re-dated, or entered late) would otherwise read as QBO-only.
    known = {d.id for d in aspire}
    strays = sorted({q.aspire_id for q in qbo if q.aspire_id and q.aspire_id not in known
                     and start_date <= q.date <= end_date})
    if strays:
        aspire += aspire_deposits(aspire_client.bank_deposits_by_id(strays))
    matches, unmatched_aspire, unmatched_qbo = match_deposits(aspire, qbo, match_days)
    tie = DepositTie(
        start_date=start_date, end_date=end_date, matches=matches,
        unmatched_aspire=unmatched_aspire, unmatched_qbo=unmatched_qbo,
        all_aspire=aspire, all_qbo=qbo,
    )

    receipts = summarize_receipts(aspire_client.payments(start_date, end_date))

    # Bank rolls. A missing account raises rather than rolling a zero balance.
    accounts = {}
    for name in bank_names:
        account = qbo_client.find_account(name)
        if not account:
            raise KeyError(f"Bank account {name!r} not found in QBO; check config/accounts.yml")
        accounts[str(account["Id"])] = name

    open_report = qbo_client.balance_sheet(prior_day(start_date))
    close_report = qbo_client.balance_sheet(end_date)
    ledger = list(iter_ledger_lines(
        qbo_client.account_ledger(start_date, end_date, list(accounts))
    ))
    grouped = group_by_account(ledger)

    rolls = [
        BankRoll(
            account_name=name,
            account_id=account_id,
            open=account_balance(open_report, name),
            close=account_balance(close_report, name),
            lines=grouped.get(account_id, []),
            tolerance=tolerance,
        )
        for account_id, name in accounts.items()
    ]

    forecast = forecast_vs_actual(cash_flow, start_date, rolls) if cash_flow else None

    return WeeklyCashRecon(
        start_date=start_date, end_date=end_date, deposits=tie, receipts=receipts,
        rolls=rolls, forecast=forecast, tolerance=tolerance, match_days=match_days,
        closing_balances=balances_by_name(close_report),
    )


# -- rendering -------------------------------------------------------------


def _deposit_line(d: Deposit) -> str:
    where = f"  {d.account}" if d.account else ""
    return f"      {d.date}  #{d.id:<12}{d.amount:>16,.2f}{where}"


def _row(label: str, amount: float, indent: int = 4, note: str = "") -> str:
    """One label/amount line with the amount right-aligned in a fixed column."""
    return f"{' ' * indent}{label:<{31 - indent}}{amount:>16,.2f}{note}"


def format_report(recon: WeeklyCashRecon) -> str:
    tie = recon.deposits
    verdict = "PASS" if recon.passes else "VARIANCE"
    if recon.passes and recon.has_pending:
        verdict = "PASS, PENDING"
    out = [
        f"Weekly cash reconciliation — {recon.start_date} .. {recon.end_date}  [{verdict}]",
        "",
        "  Deposits (Aspire BankDeposits vs QBO Deposits)",
        _row("Aspire deposits", tie.aspire_total),
        _row("QBO deposits", tie.qbo_total),
        _row("difference", tie.difference),
        f"    {'matched one-to-one':<27}{tie.matched_in_week:>16,}",
        _row(f"MISSING IN QBO ({len(tie.missing_in_qbo)})", tie.missing_total,
             note=f"   tolerance {recon.tolerance:,.2f}"),
    ]
    for d in tie.missing_in_qbo:
        out.append(_deposit_line(d))
    if tie.amount_differences:
        out.append(_row(f"AMOUNT DIFFERS ({len(tie.amount_differences)})", tie.difference_total))
        for a, q in tie.amount_differences:
            out.append(f"      Aspire #{a.id} {a.amount:,.2f}  QBO #{q.id} {q.amount:,.2f}")
    if tie.pending:
        out.append(_row(f"pending, not sent ({len(tie.pending)})", tie.pending_total))
        for d in tie.pending:
            out.append(_deposit_line(d))
    if tie.timing:
        out.append(f"    timing, twin across the week boundary ({len(tie.timing)})")
        for a, q in tie.timing:
            out.append(f"      Aspire {a.date} #{a.id}  QBO {q.date} #{q.id}  {a.amount:>14,.2f}")
    if tie.qbo_only:
        out.append(_row(f"QBO only ({len(tie.qbo_only)})", tie.qbo_only_total,
                        note="   no Aspire origin: review, not a break"))
        for d in tie.qbo_only:
            out.append(_deposit_line(d))
    if tie.qbo_by_account:
        out.append("    QBO deposits by account")
        for account, amount in tie.qbo_by_account.items():
            out.append(_row(account[:24], amount, indent=6))

    r = recon.receipts
    out += [
        "",
        "  Aspire receipts (payments dated in the week)",
        _row(f"cash payments ({r.cash_count})", r.cash_total),
        _row("credit memos (non-cash)", r.non_cash_total),
        _row(f"not yet deposited ({len(r.undeposited)})", r.undeposited_total),
    ]

    out += ["", "  Bank roll (QBO balance movement vs ledger lines)"]
    for roll in recon.rolls:
        mark = "ok" if roll.passes else "GAP"
        out += [
            f"    {roll.account_name}  [{mark}]",
            _row(f"opening {prior_day(recon.start_date)}", roll.open, indent=6),
            _row(f"+ ledger lines ({len(roll.lines)})", roll.line_total, indent=6),
            _row(f"closing {recon.end_date}", roll.close, indent=6),
            _row("unexplained", roll.gap, indent=6),
        ]
        for kind, (money_in, money_out) in roll.by_txn_type().items():
            out.append(f"        {kind[:24]:<24}{money_in:>14,.2f}{money_out:>14,.2f}")
    if not recon.bank_rolls_tie:
        out += [
            "    ** The ledger does not account for the balance movement. Figures drawn",
            "       from ledger lines, including the forecast comparison, are incomplete. **",
        ]

    f = recon.forecast
    if f:
        out += [
            "",
            f"  Forecast vs actual (snapshot {f['snapshot_as_of']}, week {f['week']})",
            f"    {'':<24}{'forecast':>14}{'actual':>14}{'variance':>14}",
            f"    {'receipts':<24}{f['forecast_receipts']:>14,.2f}"
            f"{f['actual_receipts']:>14,.2f}{f['receipts_variance']:>14,.2f}",
            f"    {'bills / disbursements':<24}{f['forecast_bills']:>14,.2f}"
            f"{f['actual_disbursements']:>14,.2f}{f['disbursements_variance']:>14,.2f}",
            f"    {'net cash':<24}{f['forecast_net']:>14,.2f}"
            f"{f['actual_net']:>14,.2f}{f['net_variance']:>14,.2f}",
        ]
        if abs(f["actual_other_inflows"]) > recon.tolerance:
            out.append(f"    other inflows in actual net {f['actual_other_inflows']:>14,.2f}"
                       "  (journal entries, loan draws)")
        if abs(f["internal_transfers_net"]) > recon.tolerance:
            out.append(f"    ** internal transfers net to {f['internal_transfers_net']:,.2f}, "
                       "not zero: one leg is outside the configured accounts **")

    return "\n".join(out)
