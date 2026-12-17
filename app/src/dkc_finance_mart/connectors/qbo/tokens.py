"""QBO OAuth2 token management.

The failure mode this module exists to prevent:

    Intuit rotates the refresh token periodically. Every refresh response MAY
    contain a new refresh_token. If you keep using the old one you stay
    authenticated right up until the old token lapses, and then the pipeline
    dies with no warning and no browser available to re-authorize.

So: every refresh compares the returned refresh token against what is stored
and writes back on any change, before the access token is handed to a caller.
A write-back failure is fatal rather than logged, because continuing would
leave the stored token permanently out of sync with Intuit's.

Lifetimes, for reference:
    access token   1 hour
    refresh token  100 days, rotates roughly daily
    100 days with no refresh at all  ->  dead, needs `authorize` again
"""

from __future__ import annotations

import base64
import logging
import threading
import time
import urllib.parse

import requests

from ..config import QBO_TOKEN_URL, ConfigError, require_env
from ..secretstore import SecretNotFound, get_store

log = logging.getLogger(__name__)

REFRESH_TOKEN_SECRET = "qbo/dkc/refresh_token"

# Refresh a little early rather than racing the expiry on a long extract.
EXPIRY_SKEW_SECONDS = 300


class ReauthorizationRequired(RuntimeError):
    """The refresh token is gone or rejected; a human must re-authorize."""


class TokenManager:
    """Supplies a valid access token, keeping the stored refresh token current."""

    def __init__(self, store=None, secret_name: str = REFRESH_TOKEN_SECRET):
        self._store = store or get_store()
        self._secret_name = secret_name
        self._lock = threading.Lock()
        self._access_token: str | None = None
        self._expires_at: float = 0.0

    # -- credentials -------------------------------------------------------

    @staticmethod
    def _basic_auth_header() -> str:
        client_id = require_env(
            "QBO_CLIENT_ID", "Use the Production key, not Development."
        )
        client_secret = require_env("QBO_CLIENT_SECRET")
        blob = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()
        return f"Basic {blob}"

    # -- refresh token storage --------------------------------------------

    def load_refresh_token(self) -> str:
        try:
            return self._store.get(self._secret_name)
        except SecretNotFound as exc:
            raise ReauthorizationRequired(
                f"No refresh token at {self._secret_name!r}. "
                "Run: python -m dkc_finance_mart.cli authorize"
            ) from exc

    def save_refresh_token(self, token: str) -> None:
        self._store.put(self._secret_name, token)

    # -- access token ------------------------------------------------------

    def access_token(self, force: bool = False) -> str:
        with self._lock:
            fresh_enough = (
                self._access_token
                and time.time() < self._expires_at - EXPIRY_SKEW_SECONDS
            )
            if fresh_enough and not force:
                return self._access_token  # type: ignore[return-value]
            return self._refresh_locked()

    def _refresh_locked(self) -> str:
        # Dev, prod and the laptop share one production refresh token. When it
        # lives in AWS, take the shared API lease around the refresh so two
        # holders never rotate it at once (see connectors/qbo/lease.py). A Glue extract
        # already holds the lease for its whole run, so this is a no-op there.
        from . import lease

        if lease.lease_enabled() and not lease.held_here():
            with lease.ApiLease.from_env().hold(wait_seconds=1800, renew=False):
                return self._refresh_with_stored_token()
        return self._refresh_with_stored_token()

    def _refresh_with_stored_token(self) -> str:
        # Re-read the stored token on every refresh: another holder may have
        # rotated it since this process last looked.
        stored = self.load_refresh_token()
        body = urllib.parse.urlencode(
            {"grant_type": "refresh_token", "refresh_token": stored}
        )
        resp = requests.post(
            QBO_TOKEN_URL,
            data=body,
            headers={
                "Authorization": self._basic_auth_header(),
                "Accept": "application/json",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            timeout=30,
        )

        if resp.status_code == 400:
            # invalid_grant here means the stored token is expired or was
            # already superseded — no amount of retrying fixes it.
            raise ReauthorizationRequired(
                "Intuit rejected the refresh token (400). Either it lapsed past "
                "100 days or a newer one was issued and not persisted. "
                "Run: python -m dkc_finance_mart.cli authorize"
            )
        if resp.status_code != 200:
            raise RuntimeError(
                f"Token refresh failed ({resp.status_code}): {resp.text[:300]}"
            )

        payload = resp.json()
        access = payload.get("access_token")
        if not access:
            raise RuntimeError("Token response contained no access_token")

        # Persist BEFORE returning. If this write fails the run must stop:
        # Intuit has already rotated, so our stored copy is now stale.
        rotated = payload.get("refresh_token")
        if rotated and rotated != stored:
            try:
                self.save_refresh_token(rotated)
            except Exception as exc:  # noqa: BLE001 - deliberately fatal
                raise RuntimeError(
                    "Refresh token was rotated by Intuit but could not be "
                    f"saved to {self._secret_name!r}: {exc}. Fix the secret "
                    "store and re-run before the old token lapses."
                ) from exc
            log.info("Refresh token rotated and persisted.")

        self._access_token = access
        self._expires_at = time.time() + int(payload.get("expires_in", 3600))
        return access

    def auth_header(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.access_token()}"}


def exchange_authorization_code(code: str, redirect_uri: str) -> dict:
    """Trade a one-time authorization code for the initial token pair.

    redirect_uri must be byte-for-byte what was sent on the authorize request
    and what is registered at developer.intuit.com. Intuit compares literally;
    a trailing slash or a different port is a mismatch and surfaces as an
    opaque invalid_grant.
    """
    resp = requests.post(
        QBO_TOKEN_URL,
        data=urllib.parse.urlencode(
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
            }
        ),
        headers={
            "Authorization": TokenManager._basic_auth_header(),
            "Accept": "application/json",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        timeout=30,
    )
    if resp.status_code != 200:
        detail = resp.text[:300]
        if "invalid_grant" in detail:
            raise ConfigError(
                "invalid_grant on code exchange. The usual cause is a "
                f"redirect_uri mismatch. Sent: {redirect_uri!r} — compare it "
                "character by character with the value registered at "
                "developer.intuit.com (scheme, host, port, path, trailing "
                "slash, case)."
            )
        raise RuntimeError(f"Code exchange failed ({resp.status_code}): {detail}")
    return resp.json()
