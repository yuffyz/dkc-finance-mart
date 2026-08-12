"""One-time interactive QBO authorization.

Run once from a laptop. Mints the first refresh token and stores it; after that
everything is headless until the 100-day clock runs out.

REDIRECT_URI is defined once and used twice — on the authorize URL and again on
the code exchange, where Intuit requires it even though no redirect occurs.
Never retype it in a second place; that is what produces invalid_grant.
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


def _build_authorize_url(client_id: str, state: str) -> str:
    return QBO_AUTH_BASE + "?" + urllib.parse.urlencode(
        {
            "client_id": client_id,
            "response_type": "code",
            "scope": SCOPE,
            "redirect_uri": REDIRECT_URI,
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


def run() -> None:
    client_id = require_env(
        "QBO_CLIENT_ID", "Use the Production key — sandbox keys cannot "
        "authorize the real DKC company."
    )
    require_env("QBO_CLIENT_SECRET")

    state = secrets.token_urlsafe(16)
    url = _build_authorize_url(client_id, state)
    port = urllib.parse.urlparse(REDIRECT_URI).port or 80

    print(f"Listening on {REDIRECT_URI}")
    print("Opening a browser. If it does not open, visit:\n")
    print(url + "\n")
    webbrowser.open(url)

    captured = _capture_callback(port)

    # CSRF check: a callback whose state does not match ours did not originate
    # from the request we just made.
    if captured.get("state") != state:
        raise ConfigError(
            f"state mismatch — aborting. Got {captured.get('state')!r}."
        )
    if "code" not in captured:
        raise ConfigError(f"No authorization code in callback: {captured}")

    realm_id = captured.get("realmId", "")
    payload = exchange_authorization_code(captured["code"], REDIRECT_URI)

    manager = TokenManager()
    manager.save_refresh_token(payload["refresh_token"])

    print("\nAuthorized.")
    print(f"  realmId        : {realm_id}")
    print(f"  access expires : {payload.get('expires_in')}s")
    print(f"  refresh token  : stored (not printed)")
    print(
        "\nConfirm realmId matches config/accounts.yml. A different value means "
        "the wrong company was authorized."
    )
