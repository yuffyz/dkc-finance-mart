"""Aspire Cloud API client.

Auth and paging follow the pattern already proven in DKC/dev/aspire_api/
aspire_report.py: POST /Authorization with ClientId + Secret for a bearer
token, then OData collections with $filter / $top / $skip.

The paging matters. A plain GET returns only the first server page, which
silently under-counts any month with more records than the page size — the
reason the January reconciliation had to be careful about its 366 invoices.
Every collection read here pages to exhaustion.
"""

from __future__ import annotations

import datetime as dt
import logging
import os
import random
import time

import requests

from ..config import ASPIRE_BASE_URL, ConfigError

log = logging.getLogger(__name__)

PAGE_SIZE = 500
MAX_PAGE_SIZE = 1000          # the API rejects $top above 1000
MAX_ATTEMPTS = 5
RETRY_STATUS = {429, 500, 502, 503, 504}


def _backoff(attempt: int) -> float:
    return min(60.0, 2.0 ** attempt * 2) + random.uniform(0, 1)


def _retry_after(resp) -> float | None:
    try:
        return float(resp.headers.get("Retry-After", ""))
    except ValueError:
        return None


class AspireClient:
    def __init__(self, base_url: str = ASPIRE_BASE_URL):
        self.base_url = base_url.rstrip("/")
        self._session = requests.Session()
        self._token: str | None = None

    # -- auth --------------------------------------------------------------

    def _authorize(self) -> str:
        client_id = os.environ.get("ASPIRE_CLIENT_ID")
        secret = os.environ.get("ASPIRE_SECRET")
        if not client_id or not secret:
            raise ConfigError(
                "Set ASPIRE_CLIENT_ID and ASPIRE_SECRET before running. "
                "Same Keychain pattern as the QBO credentials."
            )
        resp = self._session.post(
            f"{self.base_url}/Authorization",
            json={"ClientId": client_id, "Secret": secret},
            timeout=30,
        )
        if resp.status_code != 200:
            raise RuntimeError(f"Aspire auth failed ({resp.status_code}): {resp.text[:300]}")
        body = resp.json()
        token = body.get("Token") or body.get("token")
        if not token:
            raise RuntimeError(f"Aspire auth returned no token: {body}")
        return token

    @property
    def token(self) -> str:
        if self._token is None:
            self._token = self._authorize()
        return self._token

    # -- reads -------------------------------------------------------------

    def _send(self, path: str, params: dict) -> requests.Response:
        return self._session.get(
            f"{self.base_url}/{path.lstrip('/')}",
            headers={"Authorization": f"Bearer {self.token}"},
            params=params,
            timeout=90,
        )

    def get(self, path: str, params: dict | None = None) -> object:
        """One GET. Re-authorizes once on 401; retries 429, 5xx and network errors."""
        params = params or {}
        reauthorized = False
        for attempt in range(MAX_ATTEMPTS):
            try:
                resp = self._send(path, params)
            except (requests.ConnectionError, requests.Timeout) as exc:
                if attempt == MAX_ATTEMPTS - 1:
                    raise
                log.warning("Aspire GET %s: %s; retrying", path, exc)
                time.sleep(_backoff(attempt))
                continue
            if resp.status_code == 401 and not reauthorized:
                # Token expired mid-run; re-authorize once.
                self._token = None
                reauthorized = True
                continue
            if resp.status_code in RETRY_STATUS and attempt < MAX_ATTEMPTS - 1:
                wait = _retry_after(resp) or _backoff(attempt)
                log.warning("Aspire GET %s -> %s; retrying in %.0fs", path, resp.status_code, wait)
                time.sleep(wait)
                continue
            if resp.status_code != 200:
                raise RuntimeError(
                    f"Aspire GET {path} -> {resp.status_code}: {resp.text[:300]}"
                )
            return resp.json()
        raise RuntimeError(f"Aspire GET {path}: gave up after {MAX_ATTEMPTS} attempts")

    def get_page(self, path: str, params: dict) -> list[dict]:
        body = self.get(path, params)
        if isinstance(body, list):
            return body
        return body.get("value", []) if isinstance(body, dict) else []

    def iter_keyset(self, path: str, key: str, filt: str | None = None, select: str | None = None,
                    page_size: int = MAX_PAGE_SIZE):
        """Every record, ordered by an integer key, in pages of `key gt <last>`.

        Stable under concurrent edits (offset paging can skip or repeat rows when
        records are added mid-scan) and never hits an offset limit.
        """
        last = None
        while True:
            clauses = [f"({filt})"] if filt else []
            if last is not None:
                clauses.append(f"{key} gt {last}")
            params: dict = {"$orderby": key, "$top": page_size}
            if clauses:
                params["$filter"] = " and ".join(clauses)
            if select:
                params["$select"] = select
            page = self.get_page(path, params)
            yield from page
            if len(page) < page_size:
                return
            new_last = page[-1].get(key)
            if new_last is None or new_last == last:
                raise RuntimeError(f"Aspire {path}: keyset paging made no progress at {key}={last!r}")
            last = new_last

    def get_all(self, path: str, filt: str | None = None, page_size: int = PAGE_SIZE) -> list[dict]:
        """Every record matching a filter, paging through $skip/$top."""
        out: list[dict] = []
        skip = 0
        while True:
            params: dict = {"$top": page_size, "$skip": skip}
            if filt:
                params["$filter"] = filt
            batch = self.get(path, params)
            if not isinstance(batch, list):
                batch = batch.get("value", []) if isinstance(batch, dict) else []
            out.extend(batch)
            if len(batch) < page_size:
                return out
            skip += page_size

    # -- entities used by the over/under tie-out --------------------------

    def revenue_variances(self, start_date: str, end_date: str) -> list[dict]:
        """RevenueVariance rows with AdjustmentDate inside [start, end].

        This is the only place Aspire exposes EarnedRevenue and InvoiceRevenue
        side by side per Opportunity x Division x period, which is exactly what
        the QBO "Over/Under Aspire" balance aggregates.

        OData dates are unquoted literals, not strings.
        """
        filt = f"AdjustmentDate ge {start_date} and AdjustmentDate le {end_date}"
        return self.get_all("RevenueVariances", filt)

    def invoices(self, start_date: str, end_date: str) -> list[dict]:
        filt = f"InvoiceDate ge {start_date} and InvoiceDate le {end_date}"
        return self.get_all("Invoices", filt)

    def receipts(self, start_date: str, end_date: str) -> list[dict]:
        """Purchase receipts created inside [start, end].

        Filtered on CreatedDateTime rather than SyncDate or ApprovedDate: a
        receipt created in the period is in that period's scope regardless of
        whether it has been approved or pushed yet, which is what makes
        approved-but-never-synced detectable at all.

        Returns every status. Callers reconciling against QBO must narrow to
        Approved, since approval is the sync trigger — see extracts.ap_receipts.
        """
        filt = (
            f"CreatedDateTime ge {start_date} and CreatedDateTime le {end_date}"
        )
        return self.get_all("Receipts", filt)

    def payments(self, start_date: str, end_date: str) -> list[dict]:
        """Payments and credit-memo applications dated in [start, end].

        Both reduce A/R, so both belong in an A/R roll-forward. Only the cash
        types reach the bank, so PaymentType must be used to split them before
        any cash-to-deposit tie — 31 credit memos totalling 54,429.77 sat inside
        January's payment total for exactly this reason.
        """
        filt = f"PaymentDate ge {start_date} and PaymentDate le {end_date}"
        return self.get_all("Payments", filt)

    def bank_deposits(self, start_date: str, end_date: str) -> list[dict]:
        """Bank deposits dated in [start, end].

        A BankDeposit batches Payments (Payment.BankDepositID is the key) and is
        what Aspire sends to QuickBooks as a Deposit, so it is the Aspire-side
        record that should appear in the bank. DateSentToAccounting is empty
        until it has been sent — such a deposit cannot be in QBO yet.

        The upper bound is exclusive on the following day so a DepositDate
        carrying a time component on the last day is not dropped.
        """
        after_end = (dt.date.fromisoformat(end_date) + dt.timedelta(days=1)).isoformat()
        filt = f"DepositDate ge {start_date} and DepositDate lt {after_end}"
        return self.get_all("BankDeposits", filt)

    def bank_deposits_by_id(self, ids: list[str]) -> list[dict]:
        """Bank deposits by BankDepositID, in batches small enough for a URL."""
        numeric = [x for x in ids if str(x).isdigit()]   # CheckNum is free text in QBO
        out: list[dict] = []
        for i in range(0, len(numeric), 40):
            filt = " or ".join(f"BankDepositID eq {x}" for x in numeric[i:i + 40])
            out.extend(self.get_all("BankDeposits", filt))
        return out

    def undeposited_payments(self, since: str) -> list[dict]:
        """Payments dated on or after `since` not yet batched into a deposit.

        BankDepositID is set when a payment is deposited, so null means the
        check is still on hand. Current state only, like AmountRemaining.
        """
        return self.get_all(
            "Payments", f"PaymentDate ge {since} and BankDepositID eq null")

    def open_invoices(self) -> list[dict]:
        """Invoices with a non-zero balance, as of now.

        AmountRemaining is a CURRENT value — Aspire exposes no as-of-date open
        balance. Point-in-time A/R must be reconstructed from invoices and
        payment allocations, which is why the roll-forward reconciles flows
        rather than comparing balances.
        """
        return self.get_all("Invoices", "AmountRemaining ne 0")

    def vendors(self) -> list[dict]:
        """All vendors. AccountingVendorID is the QBO Vendor.Id foreign key.

        Populated on 399 of 400 sampled (2026-08-13), which makes vendor
        matching deterministic rather than a fuzzy name join.
        """
        return self.get_all("Vendors")
