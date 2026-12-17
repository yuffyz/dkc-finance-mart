"""A/P tie-out: Aspire receipts against QuickBooks bills, transaction by transaction.

Why this axis is different from over_under
------------------------------------------
Revenue and A/R reach QBO as a single monthly summary journal entry, so they can
only ever tie in aggregate. Cost does not: Aspire pushes each approved receipt
into QBO as its own Bill and stamps the reference into `Bill.PrivateNote`:

    "Aspire Receipt Number: 2615"

Verified against production 2026-08-13: 502 of 1,340 bills in 2026 YTD carry that
tag. So this axis supports genuine one-to-one matching, which makes it the place
where transaction-level reconciliation actually pays off.

Four things this has to get right
---------------------------------
1. PARTITION ON THE TAG. 838 of those 1,340 bills are manual QBO entries —
   insurance, credit cards, the parked Tree-Ex balance. They have no Aspire
   counterpart by design. Comparing account totals would be meaningless; only
   tagged bills belong in the tie-out.

2. FILTER TO APPROVED. Approval is the sync trigger: every Approved receipt
   syncs, nothing in New or Received does. Including unapproved receipts would
   show a permanent phantom variance equal to whatever is pending approval.

3. RECEIPT NUMBERS ARE NOT UNIQUE. Aspire creates revision rows sharing a
   ReceiptNumber:

       rev=None  master=None  cost=1,127.92    (original)
       rev=1     master=2451  cost=  206.70    (revision)

   Picking the wrong row invents a variance out of nothing — it produced a
   phantom $921 during development. The unique key is ReceiptID. Where a number
   maps to several rows this module disambiguates by amount against the bill and,
   failing that, reports AMBIGUOUS rather than guessing.

4. SYNCDATE IS A CLAIM, NOT A CONFIRMATION. `Receipt.SyncDate` records that
   Aspire pushed the receipt, not that QBO stored it. In May 2026 two receipts
   (#2505 $371.00, #2531 $232.02) carried a SyncDate with null SyncError and had
   no counterpart in Bill, VendorCredit or Purchase anywhere in 2026 — $603.02 of
   cost neither system flags on its own. Detecting that is the whole point.
"""

from __future__ import annotations

import calendar
import re
from collections import defaultdict
from dataclasses import dataclass, field

from ..connectors.config import Settings, load_settings
from .over_under import month_bounds  # shared period arithmetic

# Bill.PrivateNote is free text; the tag is a known prefix Aspire writes.
RECEIPT_TAG_RE = re.compile(r"Aspire Receipt Number:\s*(\d+)", re.IGNORECASE)

APPROVED_STATUS = "Approved"

# Bill.TxnDate is the VENDOR's invoice date, which can precede the period in
# which the receipt was created and approved. Querying QBO for the same month
# would drop legitimate matches, so the window is widened by a month either side.
QBO_WINDOW_MONTHS = 1

# Three bands, not two. An exact match and a penny of drift are different
# verdicts: pennies do not fail a run, but they stay visible so accumulating
# rounding drift is noticeable rather than absorbed into "matched".
#
#   gap <= EXACT_EPSILON   MATCHED          (equal, allowing for float noise)
#   gap <= tolerance       ROUNDING         (sub-material, does not fail)
#   gap >  tolerance       AMOUNT_VARIANCE  (fails)
EXACT_EPSILON = 0.005
DEFAULT_TOLERANCE = 0.05      # material threshold; what --tolerance tunes

MATCHED = "MATCHED"
ROUNDING = "ROUNDING"
AMOUNT_VARIANCE = "AMOUNT_VARIANCE"
MISSING_IN_QBO = "MISSING_IN_QBO"
ORPHAN_IN_QBO = "ORPHAN_IN_QBO"
DUPLICATE_BILLS = "DUPLICATE_BILLS"
AMBIGUOUS = "AMBIGUOUS"
NOT_SYNCED = "NOT_SYNCED"

# Statuses that mean the books and the field disagree about real money.
BREAKING = {
    AMOUNT_VARIANCE,
    MISSING_IN_QBO,
    ORPHAN_IN_QBO,
    DUPLICATE_BILLS,
    AMBIGUOUS,
    NOT_SYNCED,
}


# -- pure helpers (unit tested, no network) --------------------------------


def extract_receipt_number(private_note: str | None) -> str | None:
    """Pull the Aspire receipt number out of a QBO bill's PrivateNote."""
    if not private_note:
        return None
    match = RECEIPT_TAG_RE.search(private_note)
    return match.group(1) if match else None


def qbo_window(period: str, months: int = QBO_WINDOW_MONTHS) -> tuple[str, str]:
    """Widen a YYYY-MM period by `months` either side, for the QBO bill query."""
    start, _ = month_bounds(period)
    year, month = int(start[:4]), int(start[5:7])

    total = year * 12 + (month - 1) - months
    from_year, from_month = divmod(total, 12)
    from_month += 1

    total = year * 12 + (month - 1) + months
    to_year, to_month = divmod(total, 12)
    to_month += 1
    last = calendar.monthrange(to_year, to_month)[1]

    return (
        f"{from_year:04d}-{from_month:02d}-01",
        f"{to_year:04d}-{to_month:02d}-{last:02d}",
    )


def index_bills_by_receipt(bills: list[dict]) -> tuple[dict[str, list[dict]], int]:
    """Group tagged bills by receipt number. Returns (index, untagged_count).

    Untagged bills are manual QBO A/P and are deliberately excluded rather than
    counted as variances.
    """
    index: dict[str, list[dict]] = defaultdict(list)
    untagged = 0
    for bill in bills:
        number = extract_receipt_number(bill.get("PrivateNote"))
        if number is None:
            untagged += 1
        else:
            index[number].append(bill)
    return dict(index), untagged


def approved_receipts(receipts: list[dict]) -> list[dict]:
    return [r for r in receipts if r.get("ReceiptStatusName") == APPROVED_STATUS]


def _amount(row: dict, key: str) -> float:
    return round(float(row.get(key) or 0.0), 2)


def resolve_receipt(rows: list[dict], bill: dict | None, tolerance: float) -> dict | None:
    """Pick which Aspire row a bill corresponds to when a number repeats.

    One row is unambiguous. Several means revisions exist, so prefer the one
    whose total matches the bill; if that does not single one out, return None so
    the caller reports AMBIGUOUS instead of guessing.
    """
    if not rows:
        return None
    if len(rows) == 1:
        return rows[0]
    if bill is None:
        return None
    target = _amount(bill, "TotalAmt")
    close = [r for r in rows if abs(_amount(r, "ReceiptTotalCost") - target) <= tolerance]
    return close[0] if len(close) == 1 else None


def _keys_agree(receipt: dict, bill: dict) -> bool:
    """Bill.DocNumber carries the vendor's invoice number, independent of the tag.

    Agreement here is strong evidence the pairing is right even when amounts
    differ, which is what separates a genuine amount variance from a bill picked
    out of the wrong candidate.
    """
    vendor_inv = (receipt.get("VendorInvoiceNum") or "").strip()
    doc = (bill.get("DocNumber") or "").strip()
    return bool(vendor_inv) and vendor_inv == doc


def best_pairing(
    rows: list[dict], candidates: list[dict], tolerance: float
) -> tuple[dict | None, dict | None]:
    """Choose which (receipt row, bill) pair to compare.

    A receipt number can map to several Aspire rows (revisions) AND to several
    QBO bills (re-syncs or splits), and QBO returns bills in arbitrary order.
    Taking the first of each compared unrelated records and manufactured three
    phantom variances on the first production run.

    Preference order: amounts agree, then the vendor invoice number agrees, then
    fall back to the first of each so a genuine variance is still reported rather
    than swallowed.
    """
    if not rows:
        return None, (candidates[0] if candidates else None)
    if not candidates:
        return (rows[0] if len(rows) == 1 else None), None

    pairs = [(r, b) for r in rows for b in candidates]

    for receipt, bill in pairs:
        if abs(_amount(receipt, "ReceiptTotalCost") - _amount(bill, "TotalAmt")) <= tolerance:
            return receipt, bill

    for receipt, bill in pairs:
        if _keys_agree(receipt, bill):
            return receipt, bill

    # Nothing agrees. Only guess when the Aspire side is unambiguous.
    return (rows[0] if len(rows) == 1 else None), candidates[0]


@dataclass
class Finding:
    status: str
    receipt_number: str
    aspire_amount: float | None = None
    qbo_amount: float | None = None
    vendor: str | None = None
    sync_date: str | None = None
    qbo_id: str | None = None
    detail: str = ""

    @property
    def variance(self) -> float:
        a = self.aspire_amount or 0.0
        q = self.qbo_amount or 0.0
        return round(a - q, 2)

    @property
    def exposure(self) -> float:
        """Dollars at risk: the full amount when a side is absent, else the gap."""
        if self.status in {MISSING_IN_QBO, NOT_SYNCED, AMBIGUOUS}:
            return round(self.aspire_amount or 0.0, 2)
        if self.status in {ORPHAN_IN_QBO, DUPLICATE_BILLS}:
            # For duplicates, qbo_amount holds the total of the extra bills.
            return round(self.qbo_amount or 0.0, 2)
        return abs(self.variance)


@dataclass
class ApTieOut:
    period: str
    start_date: str
    end_date: str
    qbo_from: str
    qbo_to: str

    receipts_total: int
    receipts_approved: int
    bills_total: int
    bills_tagged: int
    bills_untagged: int
    bills_out_of_scope: int = 0

    findings: list[Finding] = field(default_factory=list)
    tolerance: float = DEFAULT_TOLERANCE

    def by_status(self, status: str) -> list[Finding]:
        return [f for f in self.findings if f.status == status]

    @property
    def matched(self) -> int:
        return len(self.by_status(MATCHED)) + len(self.by_status(ROUNDING))

    @property
    def breaks(self) -> list[Finding]:
        return sorted(
            (f for f in self.findings if f.status in BREAKING),
            key=lambda f: -f.exposure,
        )

    @property
    def exposure(self) -> float:
        return round(sum(f.exposure for f in self.breaks), 2)

    @property
    def passes(self) -> bool:
        return not self.breaks

    def as_dict(self) -> dict:
        counts: dict[str, int] = {}
        for f in self.findings:
            counts[f.status] = counts.get(f.status, 0) + 1
        return {
            "period": self.period,
            "aspire_window": [self.start_date, self.end_date],
            "qbo_window": [self.qbo_from, self.qbo_to],
            "receipts_total": self.receipts_total,
            "receipts_approved": self.receipts_approved,
            "bills_total": self.bills_total,
            "bills_tagged": self.bills_tagged,
            "bills_untagged": self.bills_untagged,
            "bills_out_of_scope": self.bills_out_of_scope,
            "matched": self.matched,
            "counts": counts,
            "exposure": self.exposure,
            "passes": self.passes,
            "tolerance": self.tolerance,
            "breaks": [
                {
                    "status": f.status,
                    "receipt_number": f.receipt_number,
                    "aspire_amount": f.aspire_amount,
                    "qbo_amount": f.qbo_amount,
                    "variance": f.variance,
                    "exposure": f.exposure,
                    "vendor": f.vendor,
                    "sync_date": f.sync_date,
                    "qbo_id": f.qbo_id,
                    "detail": f.detail,
                }
                for f in self.breaks
            ],
        }


def _vendor_name(bill: dict) -> str | None:
    return (bill.get("VendorRef") or {}).get("name")


def receipt_number_scope(receipts: list[dict]) -> tuple[set[str], int | None, int | None]:
    """Known receipt numbers and their numeric range, for scoping orphan checks.

    Receipt numbers are sequential, so the range of a window tells you which
    tagged bills that window can legitimately speak to.
    """
    known = {str(r.get("ReceiptNumber")) for r in receipts if r.get("ReceiptNumber")}
    numeric = [int(n) for n in known if n.isdigit()]
    if not numeric:
        return known, None, None
    return known, min(numeric), max(numeric)


def match(
    receipts: list[dict],
    bills: list[dict],
    tolerance: float = DEFAULT_TOLERANCE,
    known_receipts: list[dict] | None = None,
) -> tuple[list[Finding], dict]:
    """Compare approved receipts to tagged bills. Returns (findings, counts).

    `receipts` is the period under test. `known_receipts` is a WIDER window
    matching the bill query, used only to scope the reverse-direction orphan
    check — without it, every tagged bill from an adjacent month looks like an
    orphan purely because its receipt is outside the narrow window. Defaults to
    `receipts` when not supplied.
    """
    index, untagged = index_bills_by_receipt(bills)
    approved = approved_receipts(receipts)
    wide = known_receipts if known_receipts is not None else receipts
    known, lo, hi = receipt_number_scope(wide)

    # Two different jobs, two different sets.
    #
    # SCOPE comes from the narrow period: these are the receipts this run is
    # responsible for. CANDIDATE ROWS come from the wide window, because a
    # revision can be created in a later month than the original — #2551 was
    # revised on 2026-06-02 from a 2026-05-29 original, and resolving against
    # the narrow set alone compared a superseded row to a current bill and
    # reported a phantom $1,522 variance.
    scope_numbers = {str(r.get("ReceiptNumber")) for r in approved}

    rows_by_number: dict[str, list[dict]] = defaultdict(list)
    for receipt in approved_receipts(wide):
        rows_by_number[str(receipt.get("ReceiptNumber"))].append(receipt)

    findings: list[Finding] = []
    seen_numbers: set[str] = set()

    for number in sorted(scope_numbers):
        rows = rows_by_number.get(number) or [
            r for r in approved if str(r.get("ReceiptNumber")) == number
        ]
        seen_numbers.add(number)
        candidates = index.get(number, [])
        receipt, bill = best_pairing(rows, candidates, tolerance)

        # Several bills tagged with one receipt number is itself a break: the
        # extras are cost recorded in QBO with no receipt behind them.
        if len(candidates) > 1:
            extras = [c for c in candidates if c is not bill]
            findings.append(
                Finding(
                    status=DUPLICATE_BILLS,
                    receipt_number=number,
                    aspire_amount=_amount(receipt, "ReceiptTotalCost") if receipt else None,
                    qbo_amount=round(sum(_amount(c, "TotalAmt") for c in extras), 2),
                    vendor=_vendor_name(candidates[0]),
                    qbo_id=",".join(str(c.get("Id")) for c in extras),
                    detail=f"{len(candidates)} bills tagged with this receipt; "
                           f"{len(extras)} beyond the matched one — possible "
                           "double-counted cost from a re-sync or split",
                )
            )

        if receipt is None:
            findings.append(
                Finding(
                    status=AMBIGUOUS,
                    receipt_number=number,
                    aspire_amount=max(_amount(r, "ReceiptTotalCost") for r in rows),
                    qbo_amount=_amount(bill, "TotalAmt") if bill else None,
                    vendor=_vendor_name(bill) if bill else None,
                    qbo_id=bill.get("Id") if bill else None,
                    detail=f"{len(rows)} Aspire rows share this number; "
                           "could not resolve against the bill by amount",
                )
            )
            continue

        aspire_amount = _amount(receipt, "ReceiptTotalCost")
        sync_date = receipt.get("SyncDate")

        if bill is None:
            # Distinguish "Aspire never sent it" from "Aspire sent it and it
            # vanished" — different investigations entirely.
            status = MISSING_IN_QBO if sync_date else NOT_SYNCED
            detail = (
                "SyncDate is set but no tagged bill exists — verify against "
                "VendorCredit and Purchase before assuming deletion"
                if sync_date
                else "Approved in Aspire but never synced"
            )
            findings.append(
                Finding(
                    status=status,
                    receipt_number=number,
                    aspire_amount=aspire_amount,
                    sync_date=sync_date,
                    detail=detail,
                )
            )
            continue

        qbo_amount = _amount(bill, "TotalAmt")
        gap = abs(aspire_amount - qbo_amount)
        if gap <= EXACT_EPSILON:
            status = MATCHED
        elif gap <= tolerance:
            status = ROUNDING
        else:
            status = AMOUNT_VARIANCE

        findings.append(
            Finding(
                status=status,
                receipt_number=number,
                aspire_amount=aspire_amount,
                qbo_amount=qbo_amount,
                vendor=_vendor_name(bill),
                sync_date=sync_date,
                qbo_id=bill.get("Id"),
                detail="tax or rounding drift on sync" if status == ROUNDING else "",
            )
        )

    # Reverse direction: a tagged bill referencing a receipt that does not exist
    # in Aspire at all — a deleted or re-numbered receipt.
    #
    # Two exclusions keep this from firing on scope rather than substance:
    #   - the receipt exists in the wider window but was approved in a different
    #     period, so it belongs to that period's tie-out, not this one
    #   - the number sits outside the range the window covers, so this run has no
    #     basis to judge it
    out_of_scope = 0
    for number, candidates in sorted(index.items()):
        if number in seen_numbers or number in known:
            continue
        in_range = (
            lo is not None and number.isdigit() and lo <= int(number) <= hi
        )
        if not in_range:
            out_of_scope += 1
            continue
        bill = candidates[0]
        findings.append(
            Finding(
                status=ORPHAN_IN_QBO,
                receipt_number=number,
                qbo_amount=_amount(bill, "TotalAmt"),
                vendor=_vendor_name(bill),
                qbo_id=bill.get("Id"),
                detail="tagged bill whose receipt number does not exist in Aspire "
                       "within the queried window — deleted or re-numbered",
            )
        )

    counts = {
        "receipts_total": len(receipts),
        "receipts_approved": len(approved),
        "bills_total": len(bills),
        "bills_tagged": len(bills) - untagged,
        "bills_untagged": untagged,
        "bills_out_of_scope": out_of_scope,
    }
    return findings, counts


# -- orchestration ---------------------------------------------------------


def run(
    period: str,
    qbo_client,
    aspire_client,
    settings: Settings | None = None,
    tolerance: float = DEFAULT_TOLERANCE,
) -> ApTieOut:
    settings = settings or load_settings()
    start_date, end_date = month_bounds(period)
    qbo_from, qbo_to = qbo_window(period)

    bills = qbo_client.query(
        f"SELECT * FROM Bill WHERE TxnDate >= '{qbo_from}' AND TxnDate <= '{qbo_to}'"
    )
    receipts = aspire_client.receipts(start_date, end_date)

    # Second, wider Aspire read covering the same span as the bill query. Used
    # only to scope the orphan check: without it every tagged bill from an
    # adjacent month reads as an orphan, which buried two real breaks under 123
    # false ones on the first production run.
    known_receipts = aspire_client.receipts(qbo_from, qbo_to)

    findings, counts = match(
        receipts, bills, tolerance=tolerance, known_receipts=known_receipts
    )

    return ApTieOut(
        period=period,
        start_date=start_date,
        end_date=end_date,
        qbo_from=qbo_from,
        qbo_to=qbo_to,
        findings=findings,
        tolerance=tolerance,
        **counts,
    )


def format_report(tie: ApTieOut, limit: int = 25) -> str:
    verdict = "PASS" if tie.passes else "EXCEPTIONS"
    lines = [
        f"A/P receipt tie-out — {tie.period}  [{verdict}]",
        f"  aspire window : {tie.start_date} .. {tie.end_date}",
        f"  qbo window    : {tie.qbo_from} .. {tie.qbo_to}  (widened for vendor invoice dates)",
        "",
        "  Aspire",
        f"    receipts                {tie.receipts_total:>8,}",
        f"    approved (in scope)     {tie.receipts_approved:>8,}",
        "",
        "  QuickBooks",
        f"    bills in window         {tie.bills_total:>8,}",
        f"    Aspire-tagged           {tie.bills_tagged:>8,}",
        f"    untagged (manual A/P)   {tie.bills_untagged:>8,}  excluded by design",
        f"    outside receipt range   {tie.bills_out_of_scope:>8,}  excluded, out of window",
        "",
        f"  matched                   {tie.matched:>8,}",
    ]

    for status, label in (
        (ROUNDING, "rounding only"),
        (AMOUNT_VARIANCE, "amount variance"),
        (MISSING_IN_QBO, "synced, absent in QBO"),
        (NOT_SYNCED, "approved, never synced"),
        (ORPHAN_IN_QBO, "bill with no receipt"),
        (DUPLICATE_BILLS, "duplicate bills"),
        (AMBIGUOUS, "ambiguous (revisions)"),
    ):
        rows = tie.by_status(status)
        if rows:
            lines.append(f"  {label:<25} {len(rows):>8,}")

    if tie.breaks:
        lines += [
            "",
            f"  EXPOSURE               {tie.exposure:>11,.2f}",
            "",
            "  Exceptions, largest exposure first",
        ]
        for f in tie.breaks[:limit]:
            asp = f"{f.aspire_amount:,.2f}" if f.aspire_amount is not None else "—"
            qbo = f"{f.qbo_amount:,.2f}" if f.qbo_amount is not None else "—"
            lines.append(
                f"    #{f.receipt_number:<7} {f.status:<16} "
                f"aspire={asp:>12}  qbo={qbo:>12}  {f.vendor or ''}"
            )
            if f.detail:
                lines.append(f"        {f.detail}")
        hidden = len(tie.breaks) - limit
        if hidden > 0:
            lines.append(
                f"    ... and {hidden} more, totalling "
                f"{sum(f.exposure for f in tie.breaks[limit:]):,.2f} — use --json for all"
            )
    else:
        lines += ["", "  No exceptions."]

    return "\n".join(lines)
