"""QBO Accounting API v3 client.

Covers the three things the reconciliation needs and that the QuickBooks MCP
tool surface cannot reach: entity queries (JournalEntry above all), the report
endpoints, and change data capture for incremental loads.

Rate limits are 500 requests/minute per realm with a concurrency cap around 10,
so page and batch rather than fanning out per-record.
"""

from __future__ import annotations

import logging
import random
import re
import time
import urllib.parse

import requests

from ..config import Settings, load_settings
from .tokens import TokenManager

log = logging.getLogger(__name__)

# MAXRESULTS caps at 1000 server side; default is 100 if unspecified.
PAGE_SIZE = 1000
MAX_ATTEMPTS = 5
READ_TIMEOUT = 120


class QBOTransientError(RuntimeError):
    """QBO kept timing out or returning 429/5xx after every retry."""

_PAGINATION_RE = re.compile(r"\b(STARTPOSITION|MAXRESULTS)\b", re.IGNORECASE)


class QBOClient:
    def __init__(self, settings: Settings | None = None, tokens: TokenManager | None = None):
        self.settings = settings or load_settings()
        self.tokens = tokens or TokenManager()
        self._session = requests.Session()
        # QBO stamps every response with its own clock ("time"). Ingestion uses
        # it for watermarks so they never depend on the caller's clock.
        self.last_server_time: str | None = None
        if not self.settings.realm_id:
            raise ValueError("No realm_id configured (config/accounts.yml or QBO_REALM_ID)")

    # -- transport ---------------------------------------------------------

    def _url(self, path: str) -> str:
        base = self.settings.api_base
        return f"{base}/v3/company/{self.settings.realm_id}/{path.lstrip('/')}"

    def _get(self, path: str, params: dict | None = None) -> dict:
        params = dict(params or {})
        params["minorversion"] = self.settings.minor_version

        resp = None
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                resp = self._session.get(
                    self._url(path),
                    params=params,
                    headers={**self.tokens.auth_header(), "Accept": "application/json"},
                    timeout=READ_TIMEOUT,
                )
            except (requests.Timeout, requests.ConnectionError) as exc:
                # Network trouble is as transient as a 5xx. Seen live: a 90s
                # read timeout on a JournalEntry page that normally takes 2s.
                if attempt == MAX_ATTEMPTS:
                    raise QBOTransientError(
                        f"QBO GET {path} failed after {MAX_ATTEMPTS} attempts: {exc}"
                    ) from exc
                backoff = min(2 ** attempt, 30) + random.uniform(0, 1)
                log.warning("QBO %s on %s (attempt %d/%d), retrying in %.1fs",
                            type(exc).__name__, path, attempt, MAX_ATTEMPTS, backoff)
                time.sleep(backoff)
                continue

            if resp.status_code == 200:
                body = resp.json()
                if isinstance(body, dict) and body.get("time"):
                    self.last_server_time = body["time"]
                return body

            # An access token can expire mid-run on a long extract. Force one
            # refresh and retry; a second 401 is a real authorization problem.
            if resp.status_code == 401 and attempt == 1:
                log.info("401 from QBO; forcing token refresh.")
                self.tokens.access_token(force=True)
                continue

            if resp.status_code == 429 or resp.status_code >= 500:
                if attempt == MAX_ATTEMPTS:
                    break
                backoff = min(2 ** attempt, 30) + random.uniform(0, 1)
                log.warning(
                    "QBO %s on %s (attempt %d/%d), retrying in %.1fs",
                    resp.status_code, path, attempt, MAX_ATTEMPTS, backoff,
                )
                time.sleep(backoff)
                continue

            break

        error = QBOTransientError if resp.status_code == 429 or resp.status_code >= 500 else RuntimeError
        raise error(f"QBO GET {path} failed ({resp.status_code}): {resp.text[:400]}")

    # -- query -------------------------------------------------------------

    def query(self, statement: str) -> list[dict]:
        """Run a query and return every row, paging transparently.

        Do not put STARTPOSITION/MAXRESULTS in the statement — this method owns
        pagination. A hand-rolled single call silently truncates at 100 rows,
        which is the classic way a month's journal entries come back short.
        """
        if _PAGINATION_RE.search(statement):
            raise ValueError(
                "Remove STARTPOSITION/MAXRESULTS from the statement; "
                "query() paginates for you."
            )

        rows: list[dict] = []
        position = 1
        while True:
            paged = f"{statement.strip()} STARTPOSITION {position} MAXRESULTS {PAGE_SIZE}"
            body = self._get("query", {"query": paged})
            response = body.get("QueryResponse") or {}

            # The entity list is keyed by entity name (JournalEntry, Bill, ...)
            # and the key is simply absent when a page returns nothing.
            batch: list[dict] = []
            for key, value in response.items():
                if isinstance(value, list):
                    batch = value
                    break

            rows.extend(batch)
            if len(batch) < PAGE_SIZE:
                return rows
            position += PAGE_SIZE

    def query_page(self, statement: str, max_results: int = PAGE_SIZE) -> list[dict]:
        """One page from STARTPOSITION 1. For keyset paging (WHERE Id > '...'),
        which never hits QBO's pagination-offset limit (error LIST-10418)."""
        if _PAGINATION_RE.search(statement):
            raise ValueError("Remove STARTPOSITION/MAXRESULTS; query_page adds them.")
        body = self._get(
            "query", {"query": f"{statement.strip()} STARTPOSITION 1 MAXRESULTS {max_results}"}
        )
        for value in (body.get("QueryResponse") or {}).values():
            if isinstance(value, list):
                return value
        return []

    def count(self, entity: str, where: str = "") -> int:
        clause = f" WHERE {where}" if where else ""
        body = self._get("query", {"query": f"SELECT COUNT(*) FROM {entity}{clause}"})
        return int((body.get("QueryResponse") or {}).get("totalCount", 0))

    # -- reports -----------------------------------------------------------

    def report(self, name: str, **params) -> dict:
        """Raw report JSON. See qbo.reports for flattening.

        Land this unmodified before reshaping — the nested row tree is the
        authoritative QB side of every tie-out and is worth keeping verbatim.
        """
        return self._get(f"reports/{name}", params)

    def balance_sheet(self, as_of: str, accounting_method: str = "Accrual") -> dict:
        """Point-in-time balance sheet. as_of is YYYY-MM-DD."""
        return self.report(
            "BalanceSheet",
            start_date=as_of,
            end_date=as_of,
            accounting_method=accounting_method,
        )

    def general_ledger(
        self, start_date: str, end_date: str, accounting_method: str = "Accrual"
    ) -> dict:
        return self.report(
            "GeneralLedger",
            start_date=start_date,
            end_date=end_date,
            accounting_method=accounting_method,
        )

    def account_ledger(
        self, start_date: str, end_date: str, account_ids: list[str],
        accounting_method: str = "Accrual",
    ) -> dict:
        """GeneralLedger restricted to some accounts, with an explicit column set.

        Columns are named rather than defaulted so qbo.reports.iter_ledger_lines
        can address them by key; the default set varies by company preferences.
        """
        return self.report(
            "GeneralLedger",
            start_date=start_date,
            end_date=end_date,
            accounting_method=accounting_method,
            account=",".join(account_ids),
            columns="tx_date,txn_type,doc_num,name,memo,split_acc,subt_nat_amount",
        )

    def trial_balance(self, start_date: str, end_date: str) -> dict:
        return self.report("TrialBalance", start_date=start_date, end_date=end_date)

    # -- change data capture ----------------------------------------------

    def cdc(self, entities: list[str], changed_since: str) -> dict:
        """Entities changed since an ISO-8601 timestamp (with offset).

        CDC only looks back 30 days, so keep a monthly full-range backstop.
        """
        return self._get(
            "cdc",
            {"entities": ",".join(entities), "changedSince": changed_since},
        )

    # -- convenience -------------------------------------------------------

    def find_account(self, name: str) -> dict | None:
        """Look up one account by exact display name."""
        escaped = name.replace("'", "\\'")
        rows = self.query(f"SELECT * FROM Account WHERE Name = '{escaped}'")
        return rows[0] if rows else None

    def journal_entries(self, start_date: str, end_date: str) -> list[dict]:
        return self.query(
            "SELECT * FROM JournalEntry "
            f"WHERE TxnDate >= '{start_date}' AND TxnDate <= '{end_date}'"
        )

    def deposits(self, start_date: str, end_date: str) -> list[dict]:
        return self.query(
            "SELECT * FROM Deposit "
            f"WHERE TxnDate >= '{start_date}' AND TxnDate <= '{end_date}'"
        )
