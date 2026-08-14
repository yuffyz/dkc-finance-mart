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


def _cmd_ap_receipts(args) -> int:
    from .aspire.client import AspireClient
    from .extracts import ap_receipts
    from .qbo.client import QBOClient

    tie = ap_receipts.run(
        args.period,
        qbo_client=QBOClient(),
        aspire_client=AspireClient(),
        tolerance=args.tolerance,
    )
    if args.json:
        print(json.dumps(tie.as_dict(), indent=2))
    else:
        print(ap_receipts.format_report(tie))

    return 0 if tie.passes else 2


def _cmd_ar_rollforward(args) -> int:
    from .aspire.client import AspireClient
    from .extracts import ar_rollforward
    from .qbo.client import QBOClient

    roll = ar_rollforward.run(
        args.period,
        qbo_client=QBOClient(),
        aspire_client=AspireClient(),
        tolerance=args.tolerance,
        as_of=args.as_of,
    )
    if args.json:
        print(json.dumps(roll.as_dict(), indent=2))
    else:
        print(ar_rollforward.format_report(roll))

    if not roll.evaluable:
        return 3
    return 0 if roll.passes else 2


def _cmd_ar_aging(args) -> int:
    from .aspire.client import AspireClient
    from .extracts import ar_aging
    from .qbo.client import QBOClient

    aging = ar_aging.run(
        qbo_client=QBOClient(),
        aspire_client=AspireClient(),
        as_of=args.as_of,
        tolerance=args.tolerance,
        lookback_months=args.lookback_months,
    )
    if args.json:
        print(json.dumps(aging.as_dict(), indent=2))
    else:
        print(ar_aging.format_report(aging, top=args.top))

    if args.csv:
        path = aging.write_csv(args.csv)
        print(f"\n  listing written: {path}  ({len(aging.invoices):,} rows)")

    if args.html:
        from .extracts.ar_risk import score_customers, summarize
        from .extracts.ar_risk_html import write_html

        path = write_html(aging, args.html)
        stats = summarize(score_customers(aging))
        print(f"  risk report written: {path}")
        print(f"    {stats['actionable']} accounts rated critical or high, "
              f"{stats['actionable_amount']:,.2f} needing action")

    # Three outcomes, three codes: tied or informational (0), a real variance
    # (2), and "cannot tell yet" (3) so a scheduler retries instead of alerting.
    if aging.period_not_closed:
        return 3
    return 0 if aging.tied in (True, None) else 2


def _cmd_cash_flow(args) -> int:
    from .extracts import cash_flow as cf

    flow = cf.load(args.params)

    problems = flow.verify()
    if args.json:
        print(json.dumps({
            "as_of": flow.as_of,
            "total_credit_cards": flow.total_credit_cards,
            "pct_schedule_total": flow.pct_schedule_total,
            "schedule": flow.schedule(),
            "discrepancies": problems,
        }, indent=2))
    else:
        print(cf.format_report(flow))

    if args.compare_actuals:
        from .aspire.client import AspireClient
        from .qbo.client import QBOClient
        from .qbo.reports import iter_data_rows

        qbo = QBOClient()
        balances = {r.account_name: r.amount
                    for r in iter_data_rows(qbo.balance_sheet(flow.as_of))}
        try:
            open_inv = AspireClient().open_invoices()
            aspire_ar = round(
                sum(float(i.get("AmountRemaining") or 0) for i in open_inv), 2)
        except Exception as exc:  # noqa: BLE001 - comparison is advisory
            print(f"\n  (aspire unavailable: {exc})")
            aspire_ar = None

        print(f"\n  Manual figures vs QuickBooks/Aspire at {flow.as_of}")
        print(f"  {'line':<44}{'manual':>13}{'derived':>13}{'delta':>13}")
        for row in cf.compare_actuals(flow, balances, aspire_ar):
            derived = "no account" if row["derived"] is None else f"{row['derived']:,.2f}"
            delta = "" if row["delta"] is None else f"{row['delta']:,.2f}"
            print(f"  {row['label'][:43]:<44}{row['manual']:>13,.2f}{derived:>13}{delta:>13}")
        print("  Deltas are expected: cash is net of checks in transit and payroll,")
        print("  cards are live statement balances, and figures are rounded.")

    if args.xlsx:
        written = cf.write_xlsx(flow, args.xlsx)
        print(f"\n  workbook written: {written}")

    if problems:
        print("\n  DISCREPANCIES vs the source figures:", file=sys.stderr)
        for problem in problems:
            print(f"    {problem}", file=sys.stderr)
        return 2
    return 0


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

    ar = sub.add_parser(
        "ar-rollforward", help="A/R roll-forward: Aspire flows vs QBO A/R balance"
    )
    ar.add_argument("period", help="accounting period as YYYY-MM")
    ar.add_argument("--tolerance", type=float, default=1.00)
    ar.add_argument(
        "--as-of",
        dest="as_of",
        default=None,
        help="reproduce the period as it stood on this date (YYYY-MM-DD): payment "
             "allocations created on or after it are excluded. Omit for current "
             "state. Closed periods keep moving, so a reconciliation is only "
             "reproducible with its as-of date.",
    )
    ar.add_argument("--json", action="store_true")

    ag = sub.add_parser(
        "ar-aging", help="invoice-level A/R aging from Aspire, by customer"
    )
    ag.add_argument(
        "--as-of",
        dest="as_of",
        default=None,
        help="month-end date (YYYY-MM-DD) to reconstruct and tie to QBO. Omit for "
             "current state, which cannot tie — mid-month the Aspire control "
             "account carries a credit balance.",
    )
    ag.add_argument("--csv", default=None, help="write the full listing to this path")
    ag.add_argument(
        "--html",
        default=None,
        help="write a severity-rated risk report with suggested actions",
    )
    ag.add_argument("--top", type=int, default=15, help="customers to show (default 15)")
    ag.add_argument("--tolerance", type=float, default=1.00)
    ag.add_argument(
        "--lookback-months",
        dest="lookback_months",
        type=int,
        default=24,
        help="how far back to read payments when reconstructing an as-of balance "
             "(default 24)",
    )
    ag.add_argument("--json", action="store_true")

    cfp = sub.add_parser(
        "cash-flow", help="weekly cash-flow forecast in the CashFlow_Weekly format"
    )
    cfp.add_argument(
        "--params",
        required=True,
        help="snapshot YAML, e.g. config/cashflow/2026-08-11.yml",
    )
    cfp.add_argument("--xlsx", default=None, help="write the workbook to this path")
    cfp.add_argument(
        "--compare-actuals",
        action="store_true",
        dest="compare_actuals",
        help="show the QBO/Aspire position beside the manual figures",
    )
    cfp.add_argument("--json", action="store_true")

    ap = sub.add_parser(
        "ap-receipts", help="Aspire receipts vs QBO bills, transaction level"
    )
    ap.add_argument("period", help="accounting period as YYYY-MM")
    ap.add_argument(
        "--tolerance",
        type=float,
        default=0.05,
        help="material variance threshold; gaps at or below this are reported "
             "as rounding and do not fail the run (default 0.05)",
    )
    ap.add_argument("--json", action="store_true")

    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO if args.verbose else logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s",
    )

    handlers = {
        "authorize": _cmd_authorize,
        "doctor": _cmd_doctor,
        "over-under": _cmd_over_under,
        "ap-receipts": _cmd_ap_receipts,
        "ar-rollforward": _cmd_ar_rollforward,
        "ar-aging": _cmd_ar_aging,
        "cash-flow": _cmd_cash_flow,
    }
    try:
        return handlers[args.command](args)
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
