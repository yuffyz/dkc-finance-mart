"""A/R roll-forward: Aspire invoice and payment flows against QBO's A/R balance.

Why flows and not balances
--------------------------
QBO holds no individual Aspire invoices — A/R arrives as a single debit line in
the month-end summary journal entry (796,471.89 for May 2026, one line, no
customer or invoice detail). And on the Aspire side `Invoice.AmountRemaining` is
a CURRENT value; there is no as-of-date open balance to ask for. Neither system
can hand over a point-in-time subledger total, so the reconciliation is on
movement:

    beginning A/R  (QBO, day before the period)
      + invoiced        (Aspire, tax-inclusive)
      - payments/credits (Aspire)
    = ending A/R     (QBO, period end)

Three legs, same as the other extracts
--------------------------------------
    A  Aspire   invoiced less payments and credits
    B  QBO      A/R balance movement for the Aspire customer
    C  QBO      A/R journal-line movement, split into the month-end export and
                everything else

A vs B is the reconciliation. C localises a break, and it exists because the
month-end export is NOT the only thing posting to A/R: JE 129806 on 2026-05-29
carried eleven per-transaction A/R lines with bank charges netted against
revenue, apparently an electronic-payment batch. Reconciling against the summary
entry alone leaves that as an unexplained residual — a plausible shape for the
1,345.00 left open in the January 2026 close.

Two things to verify on the first run
------------------------------------
1. WHICH BALANCE. QBO A/R mixes Aspire activity with legacy non-Aspire
   customers — 67,392.96 of the January total sat outside the Aspire slice, and
   there are `Condensed Customer` journal entries from 1999-2002 still open. This
   module reads the Aspire customer's row from AgedReceivables, not total A/R.

2. TAX INCLUSION. The A/R debit is tax-inclusive: for May, 663,931.28 revenue +
   125,072.09 over/under + 7,468.52 sales tax = 796,471.89. This assumes
   `Invoice.Amount` is likewise the customer-facing total including tax. If run
   one shows a variance close to the period's Sales Tax Payable credit, that
   assumption is wrong and the tax needs adding separately.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field

from ..connectors.config import Settings, load_settings
from ..connectors.qbo.reports import row_total
from .export_status import ExportStatus, fetch_export_status
from .over_under import month_bounds, prior_day

DEFAULT_TOLERANCE = 1.00

# Aspire flags voided invoices with a CHARACTER, not a boolean. 'N' is a truthy
# string in Python, so a plain truthiness test reports every invoice as voided.
VOID_FLAG_FIELD = "InvoiceVoid"
NOT_VOID = "N"

# Payment types that never reach the bank. They reduce A/R and belong in this
# reconciliation, but must be excluded from any cash-to-deposit tie.
NON_CASH_PAYMENT_TYPES = {"credit memo", "creditmemo"}


# -- pure helpers (unit tested, no network) --------------------------------


def is_voided(invoice: dict) -> bool:
    flag = invoice.get(VOID_FLAG_FIELD)
    if flag is None:
        return False
    if isinstance(flag, bool):
        return flag
    return str(flag).strip().upper() not in {NOT_VOID, "", "FALSE", "0"}


@dataclass
class AspireFlows:
    invoiced: float
    invoice_count: int
    voided_excluded: int
    payments: float
    payment_count: int
    non_cash: float
    non_cash_count: int
    by_payment_type: dict[str, float] = field(default_factory=dict)

    @property
    def cash_payments(self) -> float:
        """Payments expected to appear as bank deposits."""
        return round(self.payments - self.non_cash, 2)

    @property
    def net_movement(self) -> float:
        return round(self.invoiced - self.payments, 2)


def summarize_invoices(invoices: list[dict]) -> tuple[float, int, int]:
    """Total invoiced, count, and how many voided rows were excluded."""
    live = [i for i in invoices if not is_voided(i)]
    total = round(sum(float(i.get("Amount") or 0.0) for i in live), 2)
    return total, len(live), len(invoices) - len(live)


def _is_non_cash(kind: str) -> bool:
    return kind.lower().replace(" ", "") in {
        t.replace(" ", "") for t in NON_CASH_PAYMENT_TYPES
    }


def summarize_payments(
    payments: list[dict], as_of: str | None = None
) -> tuple[float, int, float, int, dict]:
    """Total A/R relief from payment ALLOCATIONS, optionally as of a date.

    Two decisions here, both learned the hard way against January 2026.

    ALLOCATIONS, NOT FACE AMOUNTS. A/R is reduced when a payment is applied to
    an invoice, which is what PaymentAllocations records. Summing
    Payment.PaymentAmount instead happens to agree for checks and EFTs — they
    are applied on receipt — but not for credit memos.

    AS OF A DATE. Only 1 of January's 38 credit memos was allocated inside
    January; the rest were applied over the following seven months, one of them
    on 2026-08-11. So "January's payments" is not a fixed number — it depends on
    when you ask. Passing as_of=2026-07-18 reproduces the hand-prepared close of
    that date exactly across all five payment types; passing None gives current
    state. Neither is wrong, and a reconciliation that cannot state its as-of
    date cannot be reproduced or audited.
    """
    by_type: dict[str, float] = defaultdict(float)
    total = non_cash = 0.0
    non_cash_count = 0
    contributing = 0

    for payment in payments:
        kind = (payment.get("PaymentType") or "Unknown").strip()
        applied = 0.0
        for allocation in payment.get("PaymentAllocations") or []:
            created = str(allocation.get("CreatedDateTime") or "")[:10]
            if as_of and created and created >= as_of:
                continue
            applied += float(allocation.get("Amount") or 0.0)

        if applied == 0.0:
            continue
        contributing += 1
        by_type[kind] += applied
        total += applied
        if _is_non_cash(kind):
            non_cash += applied
            non_cash_count += 1

    return (
        round(total, 2),
        contributing,
        round(non_cash, 2),
        non_cash_count,
        {k: round(v, 2) for k, v in sorted(by_type.items())},
    )


def summarize_aspire(
    invoices: list[dict], payments: list[dict], as_of: str | None = None
) -> AspireFlows:
    invoiced, invoice_count, voided = summarize_invoices(invoices)
    paid, payment_count, non_cash, non_cash_count, by_type = summarize_payments(
        payments, as_of=as_of
    )
    return AspireFlows(
        invoiced=invoiced,
        invoice_count=invoice_count,
        voided_excluded=voided,
        payments=paid,
        payment_count=payment_count,
        non_cash=non_cash,
        non_cash_count=non_cash_count,
        by_payment_type=by_type,
    )


def split_ar_journal_lines(
    journal_entries: list[dict],
    ar_account_id: str,
    period_end: str,
    customer: str | None = None,
) -> tuple[float, int, float, int, int]:
    """A/R charges from journal lines, split by whether they are the EOM export.

    Returns (eom_movement, eom_entries, other_movement, other_entries, lines).

    Compare this against Aspire INVOICED, not against balance movement. In QBO
    customer payments are Payment transactions, not journal entries, so journal
    lines capture only the charge side — journal movement can never equal balance
    movement, and comparing them produced a meaningless six-figure "gap".

    `customer` filters on the A/R line's Entity, which is essential: twelve
    journal entries carry the date 2026-05-31 and only one is Aspire's. Four of
    the others move A/R for real customers, three of them created weeks after the
    period closed.
    """
    eom = other = 0.0
    eom_ids: set[str] = set()
    other_ids: set[str] = set()
    lines = 0

    for entry in journal_entries:
        signed = 0.0
        touched = False
        for line in entry.get("Line") or []:
            detail = line.get("JournalEntryLineDetail") or {}
            if (detail.get("AccountRef") or {}).get("value") != ar_account_id:
                continue
            if customer:
                entity = (detail.get("Entity") or {}).get("EntityRef") or {}
                if entity.get("name") != customer:
                    continue
            amount = float(line.get("Amount") or 0.0)
            posting = (detail.get("PostingType") or "").lower()
            signed += amount if posting == "debit" else -amount
            touched = True
            lines += 1
        if not touched:
            continue
        entry_id = str(entry.get("Id"))
        if str(entry.get("TxnDate"))[:10] == period_end:
            eom += signed
            eom_ids.add(entry_id)
        else:
            other += signed
            other_ids.add(entry_id)

    return round(eom, 2), len(eom_ids), round(other, 2), len(other_ids), lines


@dataclass
class ArRollforward:
    period: str
    start_date: str
    end_date: str
    customer: str
    ar_account: str
    ar_account_id: str | None

    aspire: AspireFlows

    qbo_open: float
    qbo_close: float
    eom_movement: float
    eom_entries: int
    other_movement: float
    other_entries: int
    ar_line_count: int

    as_of: str | None = None
    tolerance: float = DEFAULT_TOLERANCE
    export: ExportStatus | None = None

    @property
    def qbo_movement(self) -> float:
        return round(self.qbo_close - self.qbo_open, 2)

    @property
    def journal_movement(self) -> float:
        return round(self.eom_movement + self.other_movement, 2)

    @property
    def charges_vs_invoiced(self) -> float:
        """QBO A/R charges less Aspire invoiced.

        The correct use of the third leg: both sides are the charge side, so they
        should agree. Comparing journal movement to balance movement cannot work,
        since payments reach QBO as Payment transactions rather than journals.
        """
        return round(self.journal_movement - self.aspire.invoiced, 2)

    @property
    def implied_close(self) -> float:
        """Ending A/R the Aspire flows imply, given QBO's opening balance."""
        return round(self.qbo_open + self.aspire.net_movement, 2)

    @property
    def variance(self) -> float:
        """The reconciliation result: QBO movement less Aspire net movement."""
        return round(self.qbo_movement - self.aspire.net_movement, 2)

    @property
    def unexplained_by_eom(self) -> float:
        """Movement from postings other than the month-end export.

        Non-zero means the summary entry is not the whole story — the case the
        third leg exists to surface.
        """
        return self.other_movement

    @property
    def evaluable(self) -> bool:
        """False when Aspire's export has not posted for the period.

        QBO would hold the period's payments with none of its charge, so the
        variance would be roughly a month's revenue and mean nothing.
        """
        return self.export is None or self.export.posted

    @property
    def passes(self) -> bool:
        if not self.evaluable:
            return False
        return abs(self.variance) <= self.tolerance

    def as_dict(self) -> dict:
        return {
            "period": self.period,
            "start_date": self.start_date,
            "end_date": self.end_date,
            "customer": self.customer,
            "ar_account": self.ar_account,
            "ar_account_id": self.ar_account_id,
            "aspire_invoiced": self.aspire.invoiced,
            "aspire_invoice_count": self.aspire.invoice_count,
            "aspire_voided_excluded": self.aspire.voided_excluded,
            "aspire_payments": self.aspire.payments,
            "aspire_payment_count": self.aspire.payment_count,
            "aspire_non_cash": self.aspire.non_cash,
            "aspire_non_cash_count": self.aspire.non_cash_count,
            "aspire_cash_payments": self.aspire.cash_payments,
            "aspire_by_payment_type": self.aspire.by_payment_type,
            "aspire_net_movement": self.aspire.net_movement,
            "qbo_open": self.qbo_open,
            "qbo_close": self.qbo_close,
            "qbo_movement": self.qbo_movement,
            "qbo_implied_close": self.implied_close,
            "eom_movement": self.eom_movement,
            "eom_entries": self.eom_entries,
            "other_movement": self.other_movement,
            "other_entries": self.other_entries,
            "ar_line_count": self.ar_line_count,
            "journal_movement": self.journal_movement,
            "charges_vs_invoiced": self.charges_vs_invoiced,
            "variance": self.variance,
            "evaluable": self.evaluable,
            "export_posted": None if self.export is None else self.export.posted,
            "export_journal_entry": None if self.export is None else self.export.journal_entry_id,
            "export_created": None if self.export is None else self.export.created,
            "export_lag_days": None if self.export is None else self.export.days_after_period_end,
            "as_of": self.as_of or "current",
            "tolerance": self.tolerance,
            "passes": self.passes,
        }


# -- orchestration ---------------------------------------------------------


def run(
    period: str,
    qbo_client,
    aspire_client,
    settings: Settings | None = None,
    tolerance: float = DEFAULT_TOLERANCE,
    as_of: str | None = None,
) -> ArRollforward:
    settings = settings or load_settings()
    customer = settings.accounts.get("aspire_customer", "Aspire System")
    ar_name = settings.account_name("accounts_receivable")
    start_date, end_date = month_bounds(period)

    # The Aspire slice of A/R, not total A/R. CustomerBalance gives one total per
    # customer as of a date; its 2026-01-31 figure for the Aspire customer
    # reproduces the 2,680,872.55 in the hand-done January close exactly.
    open_report = qbo_client.report(
        "CustomerBalance", report_date=prior_day(start_date)
    )
    close_report = qbo_client.report("CustomerBalance", report_date=end_date)
    qbo_open = row_total(open_report, customer)
    qbo_close = row_total(close_report, customer)

    account = qbo_client.find_account(ar_name)
    ar_account_id = (account or {}).get("Id")

    export = fetch_export_status(qbo_client, customer, ar_account_id, end_date)

    entries = qbo_client.journal_entries(start_date, end_date)
    if ar_account_id:
        eom, eom_n, other, other_n, lines = split_ar_journal_lines(
            entries, ar_account_id, end_date, customer=customer
        )
    else:
        # Without an id, lines cannot be attributed; leave the third leg
        # unproven rather than guessing by account name inside line details.
        eom, eom_n, other, other_n, lines = 0.0, 0, 0.0, 0, 0

    aspire = summarize_aspire(
        aspire_client.invoices(start_date, end_date),
        aspire_client.payments(start_date, end_date),
        as_of=as_of,
    )

    return ArRollforward(
        period=period,
        start_date=start_date,
        end_date=end_date,
        customer=customer,
        ar_account=ar_name,
        ar_account_id=ar_account_id,
        aspire=aspire,
        qbo_open=qbo_open,
        qbo_close=qbo_close,
        eom_movement=eom,
        eom_entries=eom_n,
        other_movement=other,
        other_entries=other_n,
        ar_line_count=lines,
        as_of=as_of,
        tolerance=tolerance,
        export=export,
    )


def format_report(roll: ArRollforward) -> str:
    a = roll.aspire
    if not roll.evaluable:
        verdict = "PERIOD NOT CLOSED"
    else:
        verdict = "PASS" if roll.passes else "VARIANCE"
    lines = [
        f"A/R roll-forward — {roll.period}  [{verdict}]",
        f"  customer : {roll.customer}",
        f"  account  : {roll.ar_account} (id {roll.ar_account_id or 'not found'})",
        f"  window   : {roll.start_date} .. {roll.end_date}",
        f"  export   : {roll.export.describe() if roll.export else 'not checked'}",
        f"  as of    : {roll.as_of or 'current state'}"
        f"{'  (payment allocations after this date excluded)' if roll.as_of else ''}",
        "",
        "  Roll-forward",
        f"    beginning A/R {prior_day(roll.start_date)}   {roll.qbo_open:>16,.2f}",
        f"      + invoiced          ({a.invoice_count:>4} inv) {a.invoiced:>16,.2f}",
        f"      - payments/credits  ({a.payment_count:>4} pmt) {a.payments:>16,.2f}",
        f"    = implied ending A/R              {roll.implied_close:>16,.2f}",
        f"      actual ending A/R {roll.end_date}  {roll.qbo_close:>16,.2f}",
        "",
        f"    VARIANCE                          {roll.variance:>16,.2f}"
        f"   tolerance {roll.tolerance:,.2f}",
        "",
        "  Movement reconciliation",
        f"    Aspire net (invoiced - payments)  {a.net_movement:>16,.2f}",
        f"    QBO balance movement              {roll.qbo_movement:>16,.2f}",
        "",
        "  Charge side (QBO A/R journal lines for this customer vs Aspire invoiced)",
        f"    month-end export  ({roll.eom_entries:>3} JE)    {roll.eom_movement:>16,.2f}",
        f"    other postings    ({roll.other_entries:>3} JE)    {roll.other_movement:>16,.2f}",
        f"    total charges       ({roll.ar_line_count:>3} lines) {roll.journal_movement:>16,.2f}",
        f"    Aspire invoiced                   {roll.aspire.invoiced:>16,.2f}",
        f"    difference                        {roll.charges_vs_invoiced:>16,.2f}",
    ]

    if not roll.evaluable:
        lines += [
            "",
            "  ** PERIOD NOT CLOSED — the figures below are not a reconciliation. **",
            f"     {roll.export.reason if roll.export else ''}",
            "     Historically the export lands 10-16 days after period end.",
        ]

    if roll.evaluable and abs(roll.other_movement) > roll.tolerance:
        lines += [
            "",
            f"    ** {roll.other_entries} posting(s) outside the month-end export moved A/R by",
            f"       {roll.other_movement:,.2f}. Reconciling against the summary entry alone",
            "       would leave this as an unexplained residual. **",
        ]

    if a.by_payment_type:
        lines += ["", "  Payments by type"]
        for kind, amount in sorted(a.by_payment_type.items(), key=lambda x: -x[1]):
            note = "  non-cash" if kind.lower().replace(" ", "") in {
                t.replace(" ", "") for t in NON_CASH_PAYMENT_TYPES
            } else ""
            lines.append(f"    {kind:<22} {amount:>16,.2f}{note}")
        lines.append(f"    {'cash subtotal':<22} {a.cash_payments:>16,.2f}"
                     "  expected in bank deposits")

    if a.voided_excluded:
        lines += ["", f"  {a.voided_excluded} voided invoice(s) excluded"]

    return "\n".join(lines)
