"""Has Aspire's month-end export landed in QuickBooks yet?

Why this needs its own check
----------------------------
Aspire posts each period's revenue and A/R as one journal entry dated on the
period end — but it posts it DAYS LATER:

    2026-05-31   JE 129976   created 2026-06-10   Dr A/R  796,471.89
    2026-06-30   JE 130955   created 2026-07-16   Dr A/R  611,918.17
    2026-07-31   none as of 2026-08-13

Between month end and that posting, QuickBooks holds every payment received in
the period with none of the corresponding charge, so the Aspire control account
sits in CREDIT — it read -57,284.07 for July. Any reconciliation run in that gap
reports a variance roughly the size of a month's revenue: the July A/R aging
showed 732,538.79, which is not a reconciling difference at all, it is a missing
journal entry.

A number that large reads as a catastrophic break. Detecting the real cause and
saying "period not closed" is the difference between a useful signal and a false
alarm — and knowing whether the export has landed is worth monitoring in its own
right, given it has already slipped from day 10 to day 16.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass


@dataclass(frozen=True)
class ExportStatus:
    period_end: str
    customer: str
    posted: bool
    journal_entry_id: str | None = None
    created: str | None = None
    amount: float | None = None

    @property
    def days_after_period_end(self) -> int | None:
        if not self.created:
            return None
        try:
            end = dt.date.fromisoformat(self.period_end)
            made = dt.date.fromisoformat(self.created[:10])
        except ValueError:
            return None
        return (made - end).days

    @property
    def reason(self) -> str | None:
        """Why a control tie cannot be attempted, or None if it can."""
        if self.posted:
            return None
        return (
            f"Aspire's month-end export for {self.period_end} has not posted to "
            "QuickBooks. Until it does, QBO holds the period's payments with none "
            "of its charge, so the control account is in credit and any tie-out "
            "reports a variance roughly the size of a month's revenue."
        )

    def describe(self) -> str:
        if not self.posted:
            return f"NOT POSTED — no export dated {self.period_end}"
        lag = self.days_after_period_end
        lag_text = f", {lag} days after period end" if lag is not None else ""
        return (
            f"posted — JE {self.journal_entry_id}, Dr A/R "
            f"{self.amount:,.2f}, created {self.created}{lag_text}"
        )


def find_export(
    journal_entries: list[dict],
    ar_account_id: str,
    customer: str,
    period_end: str,
) -> ExportStatus:
    """Locate the Aspire export among journal entries dated on the period end.

    Identified by an A/R line whose Entity is the Aspire customer. That marker is
    the only one available: the export carries no DocNumber and no memo, and
    twelve entries shared the date 2026-05-31 with only one of them Aspire's.
    """
    for entry in journal_entries:
        if str(entry.get("TxnDate"))[:10] != period_end:
            continue
        for line in entry.get("Line") or []:
            detail = line.get("JournalEntryLineDetail") or {}
            if (detail.get("AccountRef") or {}).get("value") != ar_account_id:
                continue
            entity = (detail.get("Entity") or {}).get("EntityRef") or {}
            if entity.get("name") != customer:
                continue
            if (detail.get("PostingType") or "").lower() != "debit":
                continue
            return ExportStatus(
                period_end=period_end,
                customer=customer,
                posted=True,
                journal_entry_id=str(entry.get("Id")),
                created=str((entry.get("MetaData") or {}).get("CreateTime") or "")[:10]
                or None,
                amount=round(float(line.get("Amount") or 0.0), 2),
            )

    return ExportStatus(period_end=period_end, customer=customer, posted=False)


def fetch_export_status(
    qbo_client, customer: str, ar_account_id: str | None, period_end: str
) -> ExportStatus:
    """Query QBO for the period-end entries and look for the export.

    Without an A/R account id the check cannot be performed, so it reports
    not-posted rather than asserting a period is closed on no evidence.
    """
    if not ar_account_id:
        return ExportStatus(period_end=period_end, customer=customer, posted=False)
    entries = qbo_client.query(
        f"SELECT * FROM JournalEntry WHERE TxnDate = '{period_end}'"
    )
    return find_export(entries, ar_account_id, customer, period_end)
