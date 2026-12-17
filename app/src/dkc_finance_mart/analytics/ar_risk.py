"""Customer-level A/R risk scoring and suggested actions.

Why two axes
------------
Neither dollars nor days alone ranks a collections worklist. A 76,323 balance at
40 days and a 900 balance at 400 days are both problems, but they need different
people doing different things. So severity comes from an explicit matrix:

    EXPOSURE  past-due dollars        A1 >= 25k, A2 >= 10k, A3 >= 2.5k, A4 rest
    AGE       dollar-weighted days    D1 >= 90,  D2 >= 60,  D3 >= 30,   D4 rest

Age is dollar-weighted rather than a simple max: one stale 200 invoice should not
make a current 40,000 relationship look aged, and the oldest-invoice number is
reported separately for the cases where it matters.

Suggestions are derived from patterns in the data, not from severity alone —
"one large recent invoice" and "eleven invoices across four buckets" can score
the same and call for opposite responses. One is probably a disputed PO; the
other is a customer who has stopped paying.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field

from .ar_aging import (
    B_1_30,
    B_31_60,
    B_61_90,
    B_91_PLUS,
    CREDIT,
    CURRENT,
    AgedInvoice,
    ArAging,
)

PAST_DUE_BUCKETS = (B_1_30, B_31_60, B_61_90, B_91_PLUS)

CRITICAL = "critical"
HIGH = "high"
WATCH = "watch"
CURRENT_TIER = "current"
CREDIT_TIER = "credit"

SEVERITY_ORDER = [CRITICAL, HIGH, WATCH, CURRENT_TIER, CREDIT_TIER]

# Exposure thresholds, in past-due dollars.
A1, A2, A3 = 25_000.0, 10_000.0, 2_500.0
# Dollar-weighted days-past-due thresholds.
D1, D2, D3 = 90, 60, 30

# DKC's CECL allowance against the entire book, from the QBO balance sheet. Used
# to say something concrete about whether aged exposure is provided for.
CECL_ALLOWANCE = 10_305.0


def exposure_tier(past_due: float) -> str:
    if past_due >= A1:
        return "A1"
    if past_due >= A2:
        return "A2"
    if past_due >= A3:
        return "A3"
    return "A4"


def age_tier(weighted_days: float) -> str:
    if weighted_days >= D1:
        return "D1"
    if weighted_days >= D2:
        return "D2"
    if weighted_days >= D3:
        return "D3"
    return "D4"


def severity_for(past_due: float, weighted_days: float, total: float) -> str:
    """Combine the two axes. Documented in the report so it is auditable."""
    if total < 0:
        return CREDIT_TIER
    if past_due <= 0:
        return CURRENT_TIER
    a, d = exposure_tier(past_due), age_tier(weighted_days)
    if (a == "A1" and d in {"D1", "D2", "D3"}) or (a == "A2" and d == "D1"):
        return CRITICAL
    if a == "A1" or (a == "A2" and d in {"D2", "D3"}) or (a == "A3" and d == "D1"):
        return HIGH
    return WATCH


@dataclass
class CustomerRisk:
    customer: str
    total: float
    past_due: float
    over_90: float
    invoice_count: int
    by_bucket: dict[str, float]
    oldest_days: int | None
    weighted_days: float
    largest_invoice: float
    severity: str
    score: float
    share_of_book: float
    suggestions: list[str] = field(default_factory=list)

    @property
    def buckets_touched(self) -> int:
        return sum(1 for b in PAST_DUE_BUCKETS if self.by_bucket.get(b))


def _weighted_days(invoices: list[AgedInvoice]) -> float:
    """Dollar-weighted days past due across a customer's past-due invoices."""
    num = den = 0.0
    for inv in invoices:
        if inv.bucket not in PAST_DUE_BUCKETS or inv.days_past_due is None:
            continue
        num += inv.open_amount * inv.days_past_due
        den += inv.open_amount
    return round(num / den, 1) if den else 0.0


def suggest(risk: CustomerRisk, terms: str | None) -> list[str]:
    """Actions derived from the shape of the exposure, not just its size."""
    out: list[str] = []

    if risk.severity == CREDIT_TIER:
        out.append(
            f"Unapplied credit of {abs(risk.total):,.2f}. Apply it to open invoices "
            "or refund it — while it sits here it nets against other balances and "
            "understates real exposure."
        )
        return out

    if risk.severity == CURRENT_TIER:
        out.append("Nothing past due. No action.")
        return out

    if risk.over_90 >= A2:
        out.append(
            f"{risk.over_90:,.2f} is over 90 days. Escalate beyond the usual "
            "reminder cycle — a demand letter or agency placement. The CECL "
            f"allowance is {CECL_ALLOWANCE:,.0f} for the entire book, so this one "
            "account exceeds what is provided for."
        )
    elif risk.over_90 > 0:
        out.append(
            f"{risk.over_90:,.2f} is over 90 days and unlikely to clear on a "
            "reminder. Get a dated payment commitment or write it down."
        )

    if risk.buckets_touched >= 3 and risk.invoice_count >= 4:
        out.append(
            f"{risk.invoice_count} open invoices spanning {risk.buckets_touched} "
            "aging buckets — this is a payment-process failure, not a disputed "
            "invoice. Credit hold pending an agreed schedule; chasing individual "
            "invoices will not fix it."
        )
    elif risk.invoice_count == 1 and risk.by_bucket.get(B_1_30):
        out.append(
            f"A single invoice of {risk.largest_invoice:,.2f}, recently past due. "
            "Most likely administrative — confirm receipt and PO with the billing "
            "contact before escalating."
        )

    if risk.share_of_book >= 0.05:
        out.append(
            f"Concentration: {risk.share_of_book:.1%} of open A/R sits with this "
            "one account. Worth a named owner and a standing check-in regardless "
            "of aging."
        )

    if terms and "10" in terms and D3 <= risk.weighted_days < D2:
        out.append(
            f"Chronically ~{risk.weighted_days:.0f} days on {terms} terms. The "
            "terms do not match their payables cycle; either move to Net 30 with "
            "enforced escalation or stop treating this as an exception."
        )

    if not out:
        out.append(
            f"{risk.past_due:,.2f} past due at ~{risk.weighted_days:.0f} days. "
            "Standard reminder cycle."
        )
    return out


def score_customers(aging: ArAging) -> list[CustomerRisk]:
    """Rank every customer by combined exposure and age."""
    grouped: dict[str, list[AgedInvoice]] = defaultdict(list)
    for inv in aging.invoices:
        grouped[inv.customer].append(inv)

    book = sum(i.open_amount for i in aging.invoices) or 1.0
    terms_by_customer = {
        name: next((i.terms for i in items if i.terms), None)
        for name, items in grouped.items()
    }

    risks: list[CustomerRisk] = []
    for name, items in grouped.items():
        by_bucket: dict[str, float] = defaultdict(float)
        for inv in items:
            by_bucket[inv.bucket] += inv.open_amount
        total = round(sum(i.open_amount for i in items), 2)
        past_due = round(sum(by_bucket.get(b, 0.0) for b in PAST_DUE_BUCKETS), 2)
        weighted = _weighted_days(items)
        severity = severity_for(past_due, weighted, total)
        oldest = max(
            (i.days_past_due for i in items if i.days_past_due is not None),
            default=None,
        )
        risk = CustomerRisk(
            customer=name,
            total=total,
            past_due=past_due,
            over_90=round(by_bucket.get(B_91_PLUS, 0.0), 2),
            invoice_count=len(items),
            by_bucket={k: round(v, 2) for k, v in by_bucket.items()},
            oldest_days=oldest,
            weighted_days=weighted,
            largest_invoice=round(max(i.open_amount for i in items), 2),
            severity=severity,
            # Monotonic in both axes, so ranking never contradicts the matrix.
            score=round(past_due * (1 + weighted / 30.0), 2),
            share_of_book=round(total / book, 4),
        )
        risk.suggestions = suggest(risk, terms_by_customer.get(name))
        risks.append(risk)

    return sorted(
        risks,
        key=lambda r: (SEVERITY_ORDER.index(r.severity), -r.score),
    )


def summarize(risks: list[CustomerRisk]) -> dict:
    counts: dict[str, int] = {s: 0 for s in SEVERITY_ORDER}
    amounts: dict[str, float] = {s: 0.0 for s in SEVERITY_ORDER}
    for risk in risks:
        counts[risk.severity] += 1
        amounts[risk.severity] += risk.total
    return {
        "counts": counts,
        "amounts": {k: round(v, 2) for k, v in amounts.items()},
        "customers": len(risks),
        "actionable": sum(counts[s] for s in (CRITICAL, HIGH)),
        "actionable_amount": round(sum(amounts[s] for s in (CRITICAL, HIGH)), 2),
    }
