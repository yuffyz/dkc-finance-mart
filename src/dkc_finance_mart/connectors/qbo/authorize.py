"""One-time interactive QBO authorization.

Run once from a laptop. Mints the first refresh token and stores it; after that
everything is headless until the 100-day clock runs out.

Two modes, because production and development registrations differ:

    listener (default)  Serves the redirect on http://localhost:8080/callback and
                        captures the code automatically. Requires that the
                        redirect URI be a localhost URL, which Intuit permits for
                        DEVELOPMENT keys.

    --manual            Prints the authorize URL, you approve in a browser, the
                        redirect lands on a static page that displays the code,
                        and you paste it back. Required when the registered
                        redirect URI is a public HTTPS URL, since nothing local
                        can serve it. See web/qbo/callback/index.html.

Manual mode is safe: the authorization code is single-use with roughly a
10-minute lifetime, and no server needs to have processed the redirect — the
redirect_uri on the exchange is only a string that must match what was
registered and what was sent.

The redirect URI is used TWICE — on the authorize URL and again on the code
exchange, where Intuit requires it even though no redirect occurs. It is
threaded through as a single value for that reason; retyping it in a second
place is what produces invalid_grant.
"""

from __future__ import annotations

import http.server
import secrets
import threading
import urllib.parse
import webbrowser

from ..config import QBO_AUTH_BASE, ConfigError, require_env
from .tokens import TokenManager, exchange_authorization_code

# Must be registered verbatim at developer.intuit.com -> Keys & Credentials.
# http://localhost is the one non-HTTPS value Intuit accepts, and only for
# development redirect URIs.
REDIRECT_URI = "http://localhost:8080/callback"

SCOPE = "com.intuit.quickbooks.accounting"


def _build_authorize_url(client_id: str, state: str, redirect_uri: str) -> str:
    return QBO_AUTH_BASE + "?" + urllib.parse.urlencode(
        {
            "client_id": client_id,
            "response_type": "code",
            "scope": SCOPE,
            "redirect_uri": redirect_uri,
            "state": state,
        }
    )


def _capture_callback(port: int) -> dict[str, str]:
    """Serve exactly one request on localhost and return its query params."""
    captured: dict[str, str] = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - stdlib naming
            query = urllib.parse.urlparse(self.path).query
            captured.update(
                {k: v[0] for k, v in urllib.parse.parse_qs(query).items()}
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"Authorized. You can close this tab.")
            threading.Thread(target=self.server.shutdown, daemon=True).start()

        def log_message(self, *args):  # silence per-request stderr noise
            pass

    server = http.server.HTTPServer(("localhost", port), Handler)
    server.serve_forever()
    server.server_close()
    return captured


def _is_localhost(redirect_uri: str) -> bool:
    host = urllib.parse.urlparse(redirect_uri).hostname or ""
    return host in {"localhost", "127.0.0.1", "::1"}


def run(redirect_uri: str = REDIRECT_URI, manual: bool = False) -> None:
    client_id = require_env(
        "QBO_CLIENT_ID", "Use the Production key — sandbox keys cannot "
        "authorize the real DKC company."
    )
    require_env("QBO_CLIENT_SECRET")

    # A public redirect URI cannot be served locally, so refuse to pretend.
    if not manual and not _is_localhost(redirect_uri):
        raise ConfigError(
            f"{redirect_uri} is not a localhost URL, so no local listener can "
            "receive the redirect. Re-run with --manual and paste the code from "
            "the callback page."
        )

    state = secrets.token_urlsafe(16)
    url = _build_authorize_url(client_id, state, redirect_uri)

    if manual:
        print("Open this URL, approve access, then copy the code from the")
        print(f"callback page at {redirect_uri}\n")
        print(url + "\n")
        webbrowser.open(url)

        returned_state = input("state shown on the page (blank to skip): ").strip()
        if returned_state and returned_state != state:
            raise ConfigError(
                f"state mismatch — aborting. Expected {state!r}, got "
                f"{returned_state!r}. Do not use that code."
            )
        if not returned_state:
            print(f"  (skipped; the value to match was {state})")

        code = input("authorization code: ").strip()
        if not code:
            raise ConfigError("No code entered.")
        realm_id = input("realmId shown on the page: ").strip()
    else:
        port = urllib.parse.urlparse(redirect_uri).port or 80
        print(f"Listening on {redirect_uri}")
        print("Opening a browser. If it does not open, visit:\n")
        print(url + "\n")
        webbrowser.open(url)

        captured = _capture_callback(port)

        # CSRF check: a callback whose state does not match ours did not
        # originate from the request we just made.
        if captured.get("state") != state:
            raise ConfigError(
                f"state mismatch — aborting. Got {captured.get('state')!r}."
            )
        if "code" not in captured:
            raise ConfigError(f"No authorization code in callback: {captured}")
        code = captured["code"]
        realm_id = captured.get("realmId", "")

    payload = exchange_authorization_code(code, redirect_uri)

    manager = TokenManager()
    manager.save_refresh_token(payload["refresh_token"])

    print("\nAuthorized.")
    print(f"  realmId        : {realm_id or '(not captured)'}")
    print(f"  access expires : {payload.get('expires_in')}s")
    print("  refresh token  : stored (not printed)")
    print(
        "\nConfirm realmId matches config/accounts.yml. A different value means "
        "the wrong company was authorized."
    )
