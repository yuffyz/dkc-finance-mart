"""Invoice-level A/R aging from Aspire, substantiating QBO's control balance.

What this is for
----------------
QuickBooks holds Aspire A/R as a single balance on one dummy customer. It cannot
tell you who owes what. Aspire can, at invoice grain, and this produces that
listing: every open invoice, aged, grouped by customer, totalling to the figure
QBO carries in the control account.

That pairing — detail in the subledger, control total in the GL, a reconciliation
between them — is the standard way an operational system coexists with a general
ledger. An invoice does not need to appear in QuickBooks to be substantiated; it
needs to be provably part of the balance that does.

Two modes, and the difference matters
-------------------------------------
CURRENT (default). Uses `Invoice.AmountRemaining`, which Aspire maintains as a
live value. Exact and cheap, and the right thing for a collections worklist.
It cannot be tied to QBO, because mid-month the Aspire control account carries a
CREDIT balance: payments post continuously while charges post once, at month end.
On 2026-08-13 that account stood at -396,133.80 against 667,230.19 of open
Aspire invoices. Neither figure is wrong; they are as-of different things.

AS OF a month-end (`as_of`). Reconstructs each invoice's open balance from the
invoice amount less allocations created on or before the date, because Aspire
exposes no as-of-date open balance. Only this mode can tie to QBO, and only at a
month end, immediately after the summary journal entry posts.

Reconstruction needs allocation history, so it reads payments back over
`lookback_months`. Anything allocated before that window is missed, which would
understate relief and overstate open A/R — so the window is reported, never
silently applied.
"""

from __future__ import annotations

import csv
import datetime as dt
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from ..connectors.config import Settings, load_settings
from ..connectors.qbo.reports import row_total
from .export_status import fetch_export_status

DEFAULT_TOLERANCE = 1.00

# How far back to read payments when reconstructing an as-of-date balance.
DEFAULT_LOOKBACK_MONTHS = 24

CURRENT = "current"
B_1_30 = "1-30"
B_31_60 = "31-60"
B_61_90 = "61-90"
B_91_PLUS = "91+"
CREDIT = "credit"
UNDATED = "no due date"

BUCKET_ORDER = [CURRENT, B_1_30, B_31_60, B_61_90, B_91_PLUS, UNDATED, CREDIT]

# CSV only. Excel and Sheets coerce "1-30", "31-60" and "61-90" into dates on
# import — "1-30" becomes 30 January — which silently corrupts the column and is
# not recoverable from the file afterwards. Prefixing makes every value
# unambiguously text. Applied to ALL buckets, not just the date-shaped ones, so
# the column stays one uniform type for pivots and grouping.
BUCKET_EXPORT_PREFIX = "B"

VOID_FLAG_FIELD = "InvoiceVoid"


# -- pure helpers (unit tested, no network) --------------------------------


def as_date(value) -> dt.date | None:
    """Aspire returns ISO timestamps like '2025-10-16T00:00:00Z'."""
    if not value:
        return None
    try:
        return dt.date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def is_voided(invoice: dict) -> bool:
    """InvoiceVoid is a character flag ('N'/'Y'), not a boolean."""
    flag = invoice.get(VOID_FLAG_FIELD)
    if flag is None:
        return False
    if isinstance(flag, bool):
        return flag
    return str(flag).strip().upper() not in {"N", "", "FALSE", "0"}


def customer_of(invoice: dict) -> str:
    """Best available customer label.

    PropertyName is the one reliably populated — CompanyName is frequently null
    even on commercial work.
    """
    for key in ("PropertyName", "CompanyName", "BillingContactName"):
        value = (invoice.get(key) or "").strip()
        if value:
            return value
    return "(unidentified)"


def export_bucket(bucket: str) -> str:
    """Bucket label for the CSV, prefixed so spreadsheets keep it as text.

    Internal values, the JSON payload and the terminal report all keep the plain
    label; only the export is prefixed.
    """
    return f"{BUCKET_EXPORT_PREFIX}{bucket}"


def days_past_due(due_date, reference: dt.date) -> int | None:
    due = as_date(due_date)
    return None if due is None else (reference - due).days


def bucket_for(open_amount: float, days: int | None) -> str:
    """Aging bucket. Credits are separated rather than aged.

    A negative balance is an overpayment or an unapplied credit; ageing it by due
    date reads as "91+ days overdue" on money the customer does not owe.
    """
    if open_amount < 0:
        return CREDIT
    if days is None:
        return UNDATED
    if days <= 0:
        return CURRENT
    if days <= 30:
        return B_1_30
    if days <= 60:
        return B_31_60
    if days <= 90:
        return B_61_90
    return B_91_PLUS


def build_allocation_index(
    payments: list[dict], as_of: str | None = None
) -> dict[str, float]:
    """Total allocated per invoice, optionally only what was applied by a date.

    Keyed on InvoiceID. Allocations carry their own CreatedDateTime, which is
    when A/R was actually relieved — January credit memos were still being
    applied in August.
    """
    index: dict[str, float] = defaultdict(float)
    for payment in payments:
        for allocation in payment.get("PaymentAllocations") or []:
            created = str(allocation.get("CreatedDateTime") or "")[:10]
            if as_of and created and created >= as_of:
                continue
            invoice_id = allocation.get("InvoiceID")
            if invoice_id is None:
                continue
            index[str(invoice_id)] += float(allocation.get("Amount") or 0.0)
    return dict(index)


@dataclass
class AgedInvoice:
    invoice_number: str
    customer: str
    invoice_date: str | None
    due_date: str | None
    original: float
    open_amount: float
    days_past_due: int | None
    bucket: str
    terms: str | None = None

    def as_row(self) -> dict:
        return {
            "invoice_number": self.invoice_number,
            "customer": self.customer,
            "invoice_date": self.invoice_date or "",
            "due_date": self.due_date or "",
            "terms": self.terms or "",
            "original": f"{self.original:.2f}",
            "open": f"{self.open_amount:.2f}",
            "days_past_due": "" if self.days_past_due is None else self.days_past_due,
            "bucket": export_bucket(self.bucket),
        }


def age_invoices(
    invoices: list[dict],
    reference: dt.date,
    allocations: dict[str, float] | None = None,
    as_of: str | None = None,
) -> tuple[list[AgedInvoice], int, int]:
    """Age open invoices. Returns (rows, voided_excluded, out_of_scope).

    With `allocations`, each open balance is reconstructed as amount less
    allocated — the as-of-date mode. Without it, `AmountRemaining` is used.
    """
    rows: list[AgedInvoice] = []
    voided = out_of_scope = 0
    cutoff = as_date(as_of) if as_of else None

    for invoice in invoices:
        if is_voided(invoice):
            voided += 1
            continue

        issued = as_date(invoice.get("InvoiceDate"))
        if cutoff and (issued is None or issued > cutoff):
            # Issued after the as-of date, so not part of that balance.
            out_of_scope += 1
            continue

        if allocations is None:
            open_amount = round(float(invoice.get("AmountRemaining") or 0.0), 2)
        else:
            amount = float(invoice.get("Amount") or 0.0)
            applied = allocations.get(str(invoice.get("InvoiceID")), 0.0)
            open_amount = round(amount - applied, 2)

        if open_amount == 0.0:
            continue

        days = days_past_due(invoice.get("DueDate"), reference)
        rows.append(
            AgedInvoice(
                invoice_number=str(invoice.get("InvoiceNumber") or ""),
                customer=customer_of(invoice),
                invoice_date=str(invoice.get("InvoiceDate") or "")[:10] or None,
                due_date=str(invoice.get("DueDate") or "")[:10] or None,
                original=round(float(invoice.get("Amount") or 0.0), 2),
                open_amount=open_amount,
                days_past_due=days,
                bucket=bucket_for(open_amount, days),
                terms=invoice.get("PaymentTermsName"),
            )
        )

    return rows, voided, out_of_scope


@dataclass
class ArAging:
    reference_date: str
    as_of: str | None
    customer: str
    invoices: list[AgedInvoice] = field(default_factory=list)
    voided_excluded: int = 0
    out_of_scope: int = 0
    control_total: float | None = None
    lookback_months: int | None = None
    tolerance: float = DEFAULT_TOLERANCE
    control_skip_reason: str | None = None

    @property
    def total(self) -> float:
        return round(sum(i.open_amount for i in self.invoices), 2)

    @property
    def buckets(self) -> dict[str, tuple[int, float]]:
        agg: dict[str, list] = {b: [0, 0.0] for b in BUCKET_ORDER}
        for inv in self.invoices:
            agg[inv.bucket][0] += 1
            agg[inv.bucket][1] += inv.open_amount
        return {b: (n, round(v, 2)) for b, (n, v) in agg.items() if n}

    @property
    def by_customer(self) -> dict[str, float]:
        agg: dict[str, float] = defaultdict(float)
        for inv in self.invoices:
            agg[inv.customer] += inv.open_amount
        return {k: round(v, 2) for k, v in agg.items()}

    @property
    def past_due(self) -> float:
        return round(
            sum(i.open_amount for i in self.invoices
                if i.bucket in {B_1_30, B_31_60, B_61_90, B_91_PLUS}),
            2,
        )

    @property
    def over_90(self) -> float:
        return round(
            sum(i.open_amount for i in self.invoices if i.bucket == B_91_PLUS), 2
        )

    @property
    def variance(self) -> float | None:
        """Subledger total less the QBO control balance."""
        if self.control_total is None:
            return None
        return round(self.total - self.control_total, 2)

    @property
    def tied(self) -> bool | None:
        """None when no control comparison was possible — not the same as False."""
        variance = self.variance
        return None if variance is None else abs(variance) <= self.tolerance

    @property
    def period_not_closed(self) -> bool:
        """The control tie was skipped because Aspire's export has not posted.

        Distinct from current-mode, where no tie is expected. This one means
        "ask again later", and the caller should signal that rather than a pass.
        """
        return bool(self.control_skip_reason)

    def as_dict(self) -> dict:
        return {
            "reference_date": self.reference_date,
            "as_of": self.as_of or "current",
            "customer": self.customer,
            "invoice_count": len(self.invoices),
            "total": self.total,
            "past_due": self.past_due,
            "over_90": self.over_90,
            "buckets": {b: {"count": n, "amount": v}
                        for b, (n, v) in self.buckets.items()},
            "customer_count": len(self.by_customer),
            "by_customer": dict(sorted(self.by_customer.items(),
                                       key=lambda x: -x[1])),
            "control_total": self.control_total,
            "variance": self.variance,
            "tied": self.tied,
            "control_skip_reason": self.control_skip_reason,
            "period_not_closed": self.period_not_closed,
            "voided_excluded": self.voided_excluded,
            "out_of_scope": self.out_of_scope,
            "lookback_months": self.lookback_months,
            "tolerance": self.tolerance,
        }

    def write_csv(self, path: str | Path) -> Path:
        """The substantiation listing itself — one row per open invoice."""
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        fields = ["invoice_number", "customer", "invoice_date", "due_date",
                  "terms", "original", "open", "days_past_due", "bucket"]
        with path.open("w", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=fields)
            writer.writeheader()
            for inv in sorted(self.invoices,
                              key=lambda i: (i.customer, i.due_date or "")):
                writer.writerow(inv.as_row())
        return path


# -- orchestration ---------------------------------------------------------


def _shift_months(date: dt.date, months: int) -> dt.date:
    total = date.year * 12 + (date.month - 1) - months
    year, month = divmod(total, 12)
    return dt.date(year, month + 1, 1)


def run(
    qbo_client,
    aspire_client,
    as_of: str | None = None,
    settings: Settings | None = None,
    tolerance: float = DEFAULT_TOLERANCE,
    lookback_months: int = DEFAULT_LOOKBACK_MONTHS,
    today: dt.date | None = None,
) -> ArAging:
    settings = settings or load_settings()
    customer = settings.accounts.get("aspire_customer", "Aspire System")

    reference = as_date(as_of) or today or dt.date.today()

    if as_of is None:
        # Current state: AmountRemaining is authoritative and cheap.
        invoices = aspire_client.open_invoices()
        rows, voided, out_of_scope = age_invoices(invoices, reference)
        control = None
        used_lookback = None
        skip_reason = None
    else:
        # Reconstruct the balance as it stood. Needs every invoice that could
        # still have been open, plus the allocations against them.
        start = _shift_months(reference, lookback_months).isoformat()
        invoices = aspire_client.invoices(start, as_of)
        # Payments dated in the window, but only the allocations APPLIED by the
        # as-of date. A January credit memo applied on 2026-08-11 must not
        # relieve a 2026-05-31 balance, and its payment is inside this window.
        payments = aspire_client.payments(start, as_of)
        allocations = build_allocation_index(payments, as_of=as_of)
        rows, voided, out_of_scope = age_invoices(
            invoices, reference, allocations=allocations, as_of=as_of
        )
        used_lookback = lookback_months

        # Do not tie against a period whose export has not landed. QBO would hold
        # the period's payments with none of its charge, producing a variance the
        # size of a month's revenue — 732,538.79 for July 2026.
        account = qbo_client.find_account(
            settings.account_name("accounts_receivable")
        )
        status = fetch_export_status(
            qbo_client, customer, (account or {}).get("Id"), as_of
        )
        if status.posted:
            report = qbo_client.report("CustomerBalance", report_date=as_of)
            control = row_total(report, customer)
            skip_reason = None
        else:
            control = None
            skip_reason = status.reason

    return ArAging(
        reference_date=reference.isoformat(),
        as_of=as_of,
        customer=customer,
        invoices=rows,
        voided_excluded=voided,
        out_of_scope=out_of_scope,
        control_total=control,
        lookback_months=used_lookback,
        tolerance=tolerance,
        control_skip_reason=skip_reason,
    )


def format_report(aging: ArAging, top: int = 15) -> str:
    lines = [
        f"A/R aging from Aspire invoice detail — as of {aging.reference_date}",
    ]
    if aging.as_of:
        lines.append(
            f"  mode      : as-of reconstruction "
            f"(payments read back {aging.lookback_months} months)"
        )
    else:
        lines.append("  mode      : current state (Invoice.AmountRemaining)")

    lines += [
        f"  invoices  : {len(aging.invoices):,} open across "
        f"{len(aging.by_customer):,} customers",
        "",
        f"  {'bucket':<14}{'invoices':>10}{'open':>18}{'% of total':>12}",
    ]
    total = aging.total or 1.0
    for bucket, (count, amount) in aging.buckets.items():
        lines.append(
            f"  {bucket:<14}{count:>10,}{amount:>18,.2f}{amount / total * 100:>11.1f}%"
        )
    lines.append(f"  {'TOTAL':<14}{len(aging.invoices):>10,}{aging.total:>18,.2f}")

    lines += [
        "",
        f"  past due              {aging.past_due:>18,.2f}"
        f"{aging.past_due / total * 100:>11.1f}%",
        f"  over 90 days          {aging.over_90:>18,.2f}"
        f"{aging.over_90 / total * 100:>11.1f}%",
    ]

    # Control tie
    lines.append("")
    if aging.period_not_closed:
        lines += [
            "  Control tie: PERIOD NOT CLOSED",
            f"    {aging.control_skip_reason}",
            "    The subledger figures above are sound; only the tie is deferred.",
            "    Re-run once the export lands (historically 10-16 days after",
            "    period end).",
        ]
    elif aging.control_total is None:
        lines += [
            "  Control tie: NOT ATTEMPTED",
            f"    QBO holds Aspire A/R on one customer ({aging.customer}) whose",
            "    balance is only meaningful at a month end — payments post daily,",
            "    charges once a month, so mid-month it sits in credit. Re-run with",
            "    --as-of <month-end> to tie.",
        ]
    else:
        verdict = "TIED" if aging.tied else "VARIANCE"
        lines += [
            f"  Control tie: [{verdict}]",
            f"    Aspire subledger total            {aging.total:>18,.2f}",
            f"    QBO {aging.customer:<26}{aging.control_total:>18,.2f}",
            f"    variance                          {aging.variance:>18,.2f}"
            f"   tolerance {aging.tolerance:,.2f}",
        ]

    if aging.by_customer:
        lines += ["", f"  Top {top} by open balance"]
        ranked = sorted(aging.by_customer.items(), key=lambda x: -x[1])
        for name, amount in ranked[:top]:
            lines.append(f"    {name[:52]:<54}{amount:>14,.2f}")
        hidden = len(ranked) - top
        if hidden > 0:
            lines.append(
                f"    ... and {hidden} more, totalling "
                f"{sum(v for _, v in ranked[top:]):,.2f} — use --csv for the full listing"
            )

    notes = []
    if aging.voided_excluded:
        notes.append(f"{aging.voided_excluded} voided invoice(s) excluded")
    if aging.out_of_scope:
        notes.append(f"{aging.out_of_scope} invoice(s) issued after the as-of date")
    if notes:
        lines += ["", "  " + "; ".join(notes)]

    return "\n".join(lines)
