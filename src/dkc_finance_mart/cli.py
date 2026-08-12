"""Command line entry point.

    python -m dkc_finance_mart.cli authorize
    python -m dkc_finance_mart.cli doctor
    python -m dkc_finance_mart.cli over-under 2026-01 [--json] [--tolerance 1.00]
"""

from __future__ import annotations

import argparse
import json
import logging
import sys

from .config import ConfigError, load_settings


def _cmd_authorize(args) -> int:
    from .qbo.authorize import REDIRECT_URI, run

    run(redirect_uri=args.redirect_uri or REDIRECT_URI, manual=args.manual)
    return 0


def _cmd_doctor(args) -> int:
    """Check credentials and connectivity without touching business logic."""
    from .aspire.client import AspireClient
    from .qbo.client import QBOClient
    from .qbo.tokens import TokenManager

    ok = True
    settings = load_settings()
    print(f"realm            : {settings.realm_id}"
          f"{'  (SANDBOX)' if settings.sandbox else ''}")
    print(f"minorversion     : {settings.minor_version}")

    try:
        TokenManager().access_token()
        print("qbo token        : ok")
    except Exception as exc:  # noqa: BLE001 - diagnostic surface
        print(f"qbo token        : FAIL — {exc}")
        return 1

    try:
        account_name = settings.account_name("over_under")
        account = QBOClient().find_account(account_name)
        if account:
            print(f"qbo account      : ok — {account_name} (id {account['Id']})")
        else:
            print(f"qbo account      : FAIL — {account_name!r} not found")
            ok = False
    except Exception as exc:  # noqa: BLE001
        print(f"qbo account      : FAIL — {exc}")
        ok = False

    try:
        rows = AspireClient().get("RevenueVariances", {"$top": 1})
        count = len(rows) if isinstance(rows, list) else "?"
        print(f"aspire           : ok — RevenueVariances reachable ({count} row probe)")
    except Exception as exc:  # noqa: BLE001
        print(f"aspire           : FAIL — {exc}")
        ok = False

    return 0 if ok else 1


def _cmd_over_under(args) -> int:
    from .aspire.client import AspireClient
    from .extracts import over_under
    from .qbo.client import QBOClient

    tie = over_under.run(
        args.period,
        qbo_client=QBOClient(),
        aspire_client=AspireClient(),
        tolerance=args.tolerance,
    )
    if args.json:
        print(json.dumps(tie.as_dict(), indent=2))
    else:
        print(over_under.format_report(tie))

    # Non-zero exit on a real break so a scheduler notices.
    return 0 if tie.passes else 2


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="dkc-finance-mart")
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)

    auth = sub.add_parser("authorize", help="one-time QBO browser authorization")
    auth.add_argument(
        "--manual",
        action="store_true",
        help="print the URL and prompt for the code instead of running a local "
             "listener; required when the redirect URI is a public HTTPS URL",
    )
    auth.add_argument(
        "--redirect-uri",
        default=None,
        help="override the redirect URI. Must match what is registered at "
             "developer.intuit.com byte for byte.",
    )

    sub.add_parser("doctor", help="check credentials and connectivity")

    ou = sub.add_parser("over-under", help="Aspire vs QBO Over/Under tie-out")
    ou.add_argument("period", help="accounting period as YYYY-MM")
    ou.add_argument("--tolerance", type=float, default=1.00)
    ou.add_argument("--json", action="store_true")

    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO if args.verbose else logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s",
    )

    handlers = {
        "authorize": _cmd_authorize,
        "doctor": _cmd_doctor,
        "over-under": _cmd_over_under,
    }
    try:
        return handlers[args.command](args)
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
