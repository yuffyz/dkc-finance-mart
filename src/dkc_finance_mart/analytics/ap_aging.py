"""Vendor-level A/P aging from QuickBooks, with payment priority and actions.

The mirror of ar_aging, but the data and the meaning both differ
----------------------------------------------------------------
A/R detail lives in Aspire because QuickBooks holds it as one summary balance.
A/P is the opposite: Aspire pushes each approved receipt into QBO as its own
Bill, so QuickBooks IS the subledger and this reads it directly.

Severity means something different too. On the A/R side it measures the risk of
not collecting. Here it measures payment priority — the cost of *not* paying:
vendor relationships, supply continuity, and late fees. So the actions differ in
kind, not just in wording: you chase a receivable, but a payable you either pay,
negotiate, or dispute.

What the bill-based aging does NOT include
-----------------------------------------
Every one of the 207 open bills sits in the `Accounts Payable` account. The
`Contingent Liabilities` sub-account — 189,226.74, matching Tree-Ex's entire 91+
bucket — holds no bills at all; it is a journal-entry balance for what appears to
be a parked dispute. A bill-based aging therefore reconciles to the A/P account,
not to the A/P parent, and the report states the difference rather than letting
the total look wrong.
"""

from __future__ import annotations

import datetime as dt
from collections import defaultdict
from dataclasses import dataclass, field

from ..connectors.config import Settings, load_settings
from ..connectors.qbo.reports import iter_data_rows

NOT_DUE = "not due"
B_1_30 = "1-30"
B_31_60 = "31-60"
B_61_90 = "61-90"
B_91_PLUS = "91+"
UNDATED = "no due date"

BUCKET_ORDER = [NOT_DUE, B_1_30, B_31_60, B_61_90, B_91_PLUS, UNDATED]
OVERDUE_BUCKETS = (B_1_30, B_31_60, B_61_90, B_91_PLUS)

CRITICAL, HIGH, WATCH, CURRENT_TIER = "critical", "high", "watch", "current"
SEVERITY_ORDER = [CRITICAL, HIGH, WATCH, CURRENT_TIER]

# A/P balances run an order of magnitude smaller than A/R here, so the exposure
# thresholds are scaled to match: the largest single vendor is ~29k, not ~76k.
A1, A2, A3 = 10_000.0, 2_500.0, 500.0
D1, D2 = 60, 30

# Bills due inside this horizon feed the weekly cash-flow "Bills to Pay" list.
DUE_SOON_DAYS = 7

# Many tiny bills to one vendor cost more to process than they are worth.
CONSOLIDATE_MIN_BILLS = 10
CONSOLIDATE_MAX_AVERAGE = 250.0


def as_date(value) -> dt.date | None:
    if not value:
        return None
    try:
        return dt.date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def days_overdue(due, reference: dt.date) -> int | None:
    d = as_date(due)
    return None if d is None else (reference - d).days


def bucket_for(days: int | None) -> str:
    if days is None:
        return UNDATED
    if days <= 0:
        return NOT_DUE
    if days <= 30:
        return B_1_30
    if days <= 60:
        return B_31_60
    if days <= 90:
        return B_61_90
    return B_91_PLUS


def exposure_tier(overdue: float) -> str:
    if overdue >= A1:
        return "A1"
    if overdue >= A2:
        return "A2"
    if overdue >= A3:
        return "A3"
    return "A4"


def age_tier(weighted_days: float) -> str:
    if weighted_days >= D1:
        return "D1"
    if weighted_days >= D2:
        return "D2"
    return "D3"


def severity_for(overdue: float, weighted_days: float) -> str:
    if overdue <= 0:
        return CURRENT_TIER
    a, d = exposure_tier(overdue), age_tier(weighted_days)
    if a == "A1" and d in {"D1", "D2"}:
        return CRITICAL
    if a == "A1" or (a == "A2" and d in {"D1", "D2"}) or (a == "A3" and d == "D1"):
        return HIGH
    return WATCH


@dataclass
class OpenBill:
    bill_id: str
    vendor: str
    doc_number: str
    txn_date: str | None
    due_date: str | None
    total: float
    balance: float
    days_overdue: int | None
    bucket: str
    from_aspire: bool
    receipt_number: str | None = None

    def as_row(self) -> dict:
        return {
            "vendor": self.vendor,
            "bill_id": self.bill_id,
            "doc_number": self.doc_number,
            "txn_date": self.txn_date or "",
            "due_date": self.due_date or "",
            "total": f"{self.total:.2f}",
            "balance": f"{self.balance:.2f}",
            "days_overdue": "" if self.days_overdue is None else self.days_overdue,
            # Prefixed for the same reason as the A/R export: a spreadsheet
            # coerces "1-30" into 30 January.
            "bucket": f"B{self.bucket}",
            "source": "Aspire" if self.from_aspire else "Manual",
            "receipt_number": self.receipt_number or "",
        }


@dataclass
class VendorAp:
    vendor: str
    total: float
    overdue: float
    over_90: float
    bill_count: int
    by_bucket: dict[str, float]
    oldest_days: int | None
    weighted_days: float
    largest_bill: float
    due_soon: float
    aspire_bills: int
    severity: str
    score: float
    share: float
    suggestions: list[str] = field(default_factory=list)

    @property
    def average_bill(self) -> float:
        return round(self.total / self.bill_count, 2) if self.bill_count else 0.0

    @property
    def buckets_touched(self) -> int:
        return sum(1 for b in OVERDUE_BUCKETS if self.by_bucket.get(b))


def parse_bills(bills: list[dict], reference: dt.date) -> list[OpenBill]:
    import re

    tag = re.compile(r"Aspire Receipt Number:\s*(\d+)", re.I)
    out: list[OpenBill] = []
    for bill in bills:
        balance = round(float(bill.get("Balance") or 0.0), 2)
        if balance == 0:
            continue
        note = bill.get("PrivateNote") or ""
        match = tag.search(note)
        days = days_overdue(bill.get("DueDate"), reference)
        out.append(OpenBill(
            bill_id=str(bill.get("Id")),
            vendor=(bill.get("VendorRef") or {}).get("name") or "(no vendor)",
            doc_number=str(bill.get("DocNumber") or ""),
            txn_date=str(bill.get("TxnDate") or "")[:10] or None,
            due_date=str(bill.get("DueDate") or "")[:10] or None,
            total=round(float(bill.get("TotalAmt") or 0.0), 2),
            balance=balance,
            days_overdue=days,
            bucket=bucket_for(days),
            from_aspire=bool(match),
            receipt_number=match.group(1) if match else None,
        ))
    return out


def _weighted_days(bills: list[OpenBill]) -> float:
    num = den = 0.0
    for b in bills:
        if b.bucket not in OVERDUE_BUCKETS or b.days_overdue is None:
            continue
        num += b.balance * b.days_overdue
        den += b.balance
    return round(num / den, 1) if den else 0.0


def suggest(vendor: VendorAp) -> list[str]:
    out: list[str] = []

    # State the status first. Concentration and due-soon notes are relevant to a
    # current vendor too, and if one of those fired while the status line was
    # gated behind "no other suggestions", the reader lost the one fact that
    # tells them nothing is late.
    if vendor.severity == CURRENT_TIER:
        out.append("Nothing overdue. Pay to terms.")

    if vendor.over_90 > 0:
        out.append(
            f"{vendor.over_90:,.2f} is more than 90 days past due. At this age it is "
            "as likely to be a duplicate, a lost invoice, or an already-settled "
            "item as a genuine unpaid balance — confirm with the vendor before "
            "releasing payment."
        )

    if vendor.severity == CRITICAL:
        out.append(
            f"{vendor.overdue:,.2f} overdue at ~{vendor.weighted_days:.0f} days with "
            "a single vendor. Pay it or agree a written schedule now; this is the "
            "range where suppliers put accounts on hold and jobs stop."
        )

    if (vendor.bill_count >= CONSOLIDATE_MIN_BILLS
            and vendor.average_bill <= CONSOLIDATE_MAX_AVERAGE):
        out.append(
            f"{vendor.bill_count} open bills averaging {vendor.average_bill:,.2f}. "
            "Processing cost is a real share of the balance — consolidate into one "
            "payment run and ask the vendor for a monthly statement instead of "
            "per-delivery invoices."
        )

    if vendor.due_soon > 0:
        out.append(
            f"{vendor.due_soon:,.2f} falls due within {DUE_SOON_DAYS} days. Include "
            "it in this week's cash-flow Bills to Pay."
        )

    if vendor.share >= 0.10:
        out.append(
            f"{vendor.share:.0%} of open A/P sits with this vendor. Worth confirming "
            "there is a second source before the relationship is strained."
        )

    if vendor.aspire_bills and vendor.aspire_bills == vendor.bill_count:
        out.append(
            f"All {vendor.bill_count} bills came from Aspire receipts, so job costs "
            "are already captured. Approving payment will not change margin."
        )

    if not out:
        out.append(
            f"{vendor.overdue:,.2f} overdue at ~{vendor.weighted_days:.0f} days. "
            "Routine payment run."
        )
    return out


def roll_up(bills: list[OpenBill]) -> list[VendorAp]:
    grouped: dict[str, list[OpenBill]] = defaultdict(list)
    for bill in bills:
        grouped[bill.vendor].append(bill)

    book = sum(b.balance for b in bills) or 1.0
    vendors: list[VendorAp] = []
    for name, items in grouped.items():
        by_bucket: dict[str, float] = defaultdict(float)
        for bill in items:
            by_bucket[bill.bucket] += bill.balance
        total = round(sum(b.balance for b in items), 2)
        overdue = round(sum(by_bucket.get(b, 0.0) for b in OVERDUE_BUCKETS), 2)
        weighted = _weighted_days(items)
        vendor = VendorAp(
            vendor=name,
            total=total,
            overdue=overdue,
            over_90=round(by_bucket.get(B_91_PLUS, 0.0), 2),
            bill_count=len(items),
            by_bucket={k: round(v, 2) for k, v in by_bucket.items()},
            oldest_days=max((b.days_overdue for b in items
                             if b.days_overdue is not None), default=None),
            weighted_days=weighted,
            largest_bill=round(max(b.balance for b in items), 2),
            due_soon=round(sum(b.balance for b in items
                               if b.days_overdue is not None
                               and -DUE_SOON_DAYS <= b.days_overdue <= 0), 2),
            aspire_bills=sum(1 for b in items if b.from_aspire),
            severity=severity_for(overdue, weighted),
            score=round(overdue * (1 + weighted / 30.0), 2),
            share=round(total / book, 4),
        )
        vendor.suggestions = suggest(vendor)
        vendors.append(vendor)

    return sorted(vendors, key=lambda v: (SEVERITY_ORDER.index(v.severity), -v.score))


@dataclass
class ApAging:
    reference_date: str
    bills: list[OpenBill]
    vendors: list[VendorAp]
    gl_ap_account: float | None = None
    gl_excluded: dict[str, float] = field(default_factory=dict)
    tolerance: float = 1.00

    @property
    def total(self) -> float:
        return round(sum(b.balance for b in self.bills), 2)

    @property
    def overdue(self) -> float:
        return round(sum(v.overdue for v in self.vendors), 2)

    @property
    def over_90(self) -> float:
        return round(sum(v.over_90 for v in self.vendors), 2)

    @property
    def due_soon(self) -> float:
        return round(sum(v.due_soon for v in self.vendors), 2)

    @property
    def buckets(self) -> dict[str, tuple[int, float]]:
        agg: dict[str, list] = {b: [0, 0.0] for b in BUCKET_ORDER}
        for bill in self.bills:
            agg[bill.bucket][0] += 1
            agg[bill.bucket][1] += bill.balance
        return {b: (n, round(v, 2)) for b, (n, v) in agg.items() if n}

    @property
    def variance(self) -> float | None:
        """Bill subledger against the A/P control account."""
        if self.gl_ap_account is None:
            return None
        return round(self.total - self.gl_ap_account, 2)

    @property
    def tied(self) -> bool | None:
        v = self.variance
        return None if v is None else abs(v) <= self.tolerance

    @property
    def counts(self) -> dict[str, int]:
        out = {s: 0 for s in SEVERITY_ORDER}
        for v in self.vendors:
            out[v.severity] += 1
        return out

    @property
    def actionable(self) -> tuple[int, float]:
        rows = [v for v in self.vendors if v.severity in (CRITICAL, HIGH)]
        return len(rows), round(sum(v.total for v in rows), 2)

    def as_dict(self) -> dict:
        n, amount = self.actionable
        return {
            "reference_date": self.reference_date,
            "bill_count": len(self.bills),
            "vendor_count": len(self.vendors),
            "total": self.total,
            "overdue": self.overdue,
            "over_90": self.over_90,
            "due_soon": self.due_soon,
            "buckets": {b: {"count": c, "amount": a}
                        for b, (c, a) in self.buckets.items()},
            "counts": self.counts,
            "actionable_vendors": n,
            "actionable_amount": amount,
            "gl_ap_account": self.gl_ap_account,
            "variance": self.variance,
            "tied": self.tied,
            "gl_excluded": self.gl_excluded,
        }


# -- orchestration ---------------------------------------------------------


def run(
    qbo_client,
    settings: Settings | None = None,
    today: dt.date | None = None,
    tolerance: float = 1.00,
) -> ApAging:
    settings = settings or load_settings()
    reference = today or dt.date.today()

    raw = qbo_client.query("SELECT * FROM Bill WHERE Balance > '0'")
    bills = parse_bills(raw, reference)
    vendors = roll_up(bills)

    # Tie the bill subledger to the A/P control account, and report the parked
    # sub-account balances separately rather than folding them in.
    rows = {r.account_name: r.amount
            for r in iter_data_rows(qbo_client.balance_sheet(reference.isoformat()))}
    excluded = {
        name: rows[name]
        for name in settings.exclusions.get("ap_subaccounts", [])
        if name in rows
    }

    return ApAging(
        reference_date=reference.isoformat(),
        bills=bills,
        vendors=vendors,
        gl_ap_account=rows.get("Accounts Payable"),
        gl_excluded=excluded,
        tolerance=tolerance,
    )
