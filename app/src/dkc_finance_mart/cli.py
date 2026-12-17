"""Command line entry point.

    python -m dkc_finance_mart.cli authorize
    python -m dkc_finance_mart.cli doctor
    python -m dkc_finance_mart.cli over-under 2026-01 [--json] [--tolerance 1.00]
    python -m dkc_finance_mart.cli cash-recon [--week-start 2026-09-21] [--params ...]
    python -m dkc_finance_mart.cli gold-workbook [--views a,b] [--env prod|dev] [--out FILE]
"""

from __future__ import annotations

import argparse
import json
import logging
import sys

from .connectors.config import ConfigError, load_settings


def _cmd_authorize(args) -> int:
    from .connectors.qbo.authorize import REDIRECT_URI, run

    run(redirect_uri=args.redirect_uri or REDIRECT_URI, manual=args.manual)
    return 0


def _cmd_doctor(args) -> int:
    """Check credentials and connectivity without touching business logic."""
    from .connectors.aspire.client import AspireClient
    from .connectors.qbo.client import QBOClient
    from .connectors.qbo.tokens import TokenManager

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
    from .connectors.aspire.client import AspireClient
    from .analytics import over_under
    from .connectors.qbo.client import QBOClient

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
    from .connectors.aspire.client import AspireClient
    from .analytics import ap_receipts
    from .connectors.qbo.client import QBOClient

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
    from .connectors.aspire.client import AspireClient
    from .analytics import ar_rollforward
    from .analytics.ar_rollforward_report import (
        Series, month_label, periods_between, status_of, write_html, write_xlsx,
    )
    from .connectors.qbo.client import QBOClient

    qbo, aspire = QBOClient(), AspireClient()
    periods = periods_between(args.period, args.through or args.period)

    results = []
    for period in periods:
        if len(periods) > 1:
            print(f"  {period} ...", flush=True)
        results.append(ar_rollforward.run(
            period, qbo_client=qbo, aspire_client=aspire,
            tolerance=args.tolerance, as_of=args.as_of,
        ))

    series = Series(periods=results, as_of=args.as_of, tolerance=args.tolerance)

    if args.json:
        print(json.dumps(series.as_dict() if len(results) > 1
                         else results[0].as_dict(), indent=2))
    elif len(results) == 1:
        print(ar_rollforward.format_report(results[0]))
    else:
        print(f"\nA/R roll-forward — {month_label(periods[0])} to "
              f"{month_label(periods[-1])}   as of {args.as_of or 'current state'}\n")
        print(f"  {'period':<10}{'beginning':>14}{'invoiced':>14}{'payments':>14}"
              f"{'close':>14}{'variance':>13}  status")
        for roll in results:
            _, label = status_of(roll)
            var = f"{roll.variance:,.2f}" if roll.evaluable else "—"
            print(f"  {month_label(roll.period):<10}{roll.qbo_open:>14,.2f}"
                  f"{roll.aspire.invoiced:>14,.2f}{roll.aspire.payments:>14,.2f}"
                  f"{roll.qbo_close:>14,.2f}{var:>13}  {label}")
        print(f"\n  {'TOTAL':<10}{'':>14}{series.invoiced:>14,.2f}"
              f"{series.payments:>14,.2f}{'':>14}"
              f"{series.cumulative_variance:>13,.2f}  cumulative")
        print(f"\n  {len(series.failing)} of {len(series.evaluable)} evaluable "
              f"periods do not tie")
        if series.worst and not series.worst.passes:
            print(f"  largest: {month_label(series.worst.period)} "
                  f"{series.worst.variance:,.2f}")

    if args.xlsx:
        print(f"\n  workbook written: {write_xlsx(series, args.xlsx)}")
    if args.html:
        print(f"  report written:   {write_html(series, args.html)}")

    if series.not_closed:
        return 3
    return 0 if not series.failing else 2


def _cmd_ar_aging(args) -> int:
    from .connectors.aspire.client import AspireClient
    from .analytics import ar_aging
    from .connectors.qbo.client import QBOClient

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
        from .analytics.ar_risk import score_customers, summarize
        from .analytics.ar_risk_html import write_html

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
    from .analytics import cash_flow as cf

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
        from .connectors.aspire.client import AspireClient
        from .connectors.qbo.client import QBOClient
        from .connectors.qbo.reports import iter_data_rows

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


def _load_snapshot(path: str, tab: str | None):
    from .analytics import cash_flow as cf

    if path.lower().endswith((".xlsx", ".xlsm")):
        return cf.load_xlsx(path, tab)
    return cf.load(path)


def _cmd_cash_recon(args) -> int:
    import datetime as dt

    from .connectors.aspire.client import AspireClient
    from .analytics import cash_recon
    from .connectors.qbo.client import QBOClient

    qbo, aspire = QBOClient(), AspireClient()
    flow = _load_snapshot(args.params, args.tab) if args.params else None
    # The week just ended is planned on an earlier tab than the one being rolled
    # forward, so the forecast comparison can read a different tab.
    forecast_flow = (_load_snapshot(args.params, args.forecast_tab)
                     if args.params and args.forecast_tab else flow)

    week_start = args.week_start or cash_recon.last_completed_week(dt.date.today())
    recon = cash_recon.run(
        week_start,
        qbo_client=qbo,
        aspire_client=aspire,
        tolerance=args.tolerance,
        match_days=args.match_days,
        cash_flow=forecast_flow,
    )
    if args.json:
        print(json.dumps(recon.as_dict(), indent=2))
    else:
        print(cash_recon.format_report(recon))
        if forecast_flow and recon.forecast is None:
            print(f"\n  (snapshot {forecast_flow.tab_name} has no week starting "
                  f"{recon.start_date}; pass --forecast-tab for the tab that planned it)")

    if args.xlsx is not None:
        from pathlib import Path

        from .connectors.config import APP_ROOT
        from .analytics import cash_recon_report

        out = sys.stderr if args.json else sys.stdout
        positions: dict = {}
        if args.as_of:
            positions["as_of"] = args.as_of
            positions["balances"] = cash_recon.balances_by_name(qbo.balance_sheet(args.as_of))
        try:
            open_inv = aspire.open_invoices()
            aspire_ar = round(sum(float(i.get("AmountRemaining") or 0) for i in open_inv), 2)
            since = (dt.date.today() - dt.timedelta(days=365)).isoformat()
            positions["undeposited"], stale = cash_recon.split_undeposited(
                aspire.undeposited_payments(since), args.as_of or recon.end_date)
            if stale:
                print(f"\n  {len(stale)} Aspire check/cash payment(s) over 30 days old and never "
                      "deposited — not counted as on hand:", file=out)
                for payment in stale:
                    print(f"    {str(payment.get('PaymentDate'))[:10]}  "
                          f"{payment.get('PaymentType'):<6}{float(payment.get('PaymentAmount') or 0):>12,.2f}"
                          f"  #{payment.get('PaymentID')}", file=out)
        except Exception as exc:  # noqa: BLE001 - A/R is carried if Aspire is down
            print(f"\n  (aspire unavailable, A/R and undeposited carried: {exc})",
                  file=sys.stderr)
            aspire_ar = None

        path = Path(args.xlsx) if args.xlsx else (
            APP_ROOT / "out" / cash_recon_report.default_filename(recon, args.as_of))
        written = cash_recon_report.write_xlsx(
            recon, path, flow=flow, aspire_ar=aspire_ar, recon_flow=forecast_flow, **positions)
        print(f"\n  workbook written: {written}", file=out)

        if flow:
            rolled, _ = cash_recon_report.roll_forward(recon, flow, aspire_ar, **positions)
            print(f"\n  Generated {rolled.tab_name} vs {flow.tab_name} (as prepared)", file=out)
            print(f"  {'line':<44}{'generated':>14}{'prepared':>12}{'delta':>13}", file=out)
            for row in cash_recon_report.compare_to_snapshot(rolled, flow):
                ours = "" if row["generated"] is None else f"{row['generated']:,.2f}"
                theirs = "" if row["manual"] is None else f"{row['manual']:,.2f}"
                delta = "" if row["delta"] is None else f"{row['delta']:,.2f}"
                print(f"  {row['label'][:43]:<44}{ours:>14}{theirs:>12}{delta:>13}", file=out)

    # A real break (2) outranks "cannot tell yet" (3): deposits not yet sent to
    # accounting do not make a missing one or a bank-roll gap any less real.
    if not recon.passes:
        return 2
    return 3 if recon.has_pending else 0


def _cmd_cash_flow_import(args) -> int:
    from .analytics import cash_flow as cf
    from .connectors.config import APP_ROOT

    flow = cf.load_xlsx(args.xlsx, args.tab)
    problems = flow.verify()
    written = cf.dump(flow, args.out or str(APP_ROOT / "cashflow" / f"{flow.as_of}.yml"))
    print(f"  {flow.tab_name}: {len(flow.weeks)} weeks, "
          f"{sum(len(w.bills) for w in flow.weeks)} bills -> {written}")
    for problem in problems:
        print(f"    {problem}", file=sys.stderr)
    return 2 if problems else 0


def _cmd_ap_aging(args) -> int:
    from .analytics import ap_aging
    from .analytics.ap_aging_report import write_html, write_xlsx
    from .connectors.qbo.client import QBOClient

    aging = ap_aging.run(qbo_client=QBOClient(), tolerance=args.tolerance)

    if args.json:
        print(json.dumps(aging.as_dict(), indent=2))
    else:
        from .analytics.ap_aging_report import BUCKET_LABELS, SEVERITY_LABELS

        print(f"A/P aging — as of {aging.reference_date}")
        print(f"  {len(aging.bills)} open bills across {len(aging.vendors)} vendors\n")
        print(f"  {'bucket':<14}{'bills':>8}{'balance':>16}{'share':>9}")
        total = aging.total or 1.0
        for bucket, (count, amount) in aging.buckets.items():
            print(f"  {BUCKET_LABELS[bucket]:<14}{count:>8}{amount:>16,.2f}"
                  f"{amount / total:>8.1%}")
        print(f"  {'TOTAL':<14}{len(aging.bills):>8}{aging.total:>16,.2f}")
        print(f"\n  overdue               {aging.overdue:>16,.2f}"
              f"{aging.overdue / total:>8.1%}")
        print(f"  over 90 days          {aging.over_90:>16,.2f}"
              f"{aging.over_90 / total:>8.1%}")
        print(f"  due within 7 days     {aging.due_soon:>16,.2f}")
        if aging.gl_ap_account is not None:
            verdict = "TIED" if aging.tied else "VARIANCE"
            print(f"\n  GL reconciliation [{verdict}]")
            print(f"    open bills          {aging.total:>16,.2f}")
            print(f"    QBO Accounts Payable{aging.gl_ap_account:>16,.2f}")
            print(f"    variance            {aging.variance:>16,.2f}")
        for name, amount in aging.gl_excluded.items():
            print(f"    {name[:26]:<26}{amount:>10,.2f}  excluded, holds no bills")
        count, amount = aging.actionable
        print(f"\n  {count} vendors rated critical or high, {amount:,.2f} needing a decision")
        for vendor in [v for v in aging.vendors
                       if v.severity in ("critical", "high")][:12]:
            print(f"    {SEVERITY_LABELS[vendor.severity]:<9}"
                  f"{vendor.vendor[:38]:<40}{vendor.total:>12,.2f}"
                  f"{vendor.weighted_days:>6.0f}d{vendor.bill_count:>4}b")

    if args.xlsx:
        print(f"\n  workbook written: {write_xlsx(aging, args.xlsx)}")
    if args.html:
        print(f"  report written:   {write_html(aging, args.html)}")

    return 0 if aging.tied in (True, None) else 2


def _cmd_gold_workbook(args) -> int:
    from pathlib import Path

    from .analytics import gold_workbook

    views = [v.strip() for v in args.views.split(",") if v.strip()] if args.views else None
    path, _ = gold_workbook.run(args.env, views, Path(args.out) if args.out else None)
    print(f"\n  workbook written: {path}")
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
    ar.add_argument(
        "--through",
        default=None,
        help="run a series of periods, e.g. --through 2026-06. Omit for one period.",
    )
    ar.add_argument("--xlsx", default=None, help="write the roll-forward workbook")
    ar.add_argument("--html", default=None, help="write the roll-forward report")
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
        help="snapshot YAML, e.g. app/cashflow/2026-08-11.yml",
    )
    cfp.add_argument("--xlsx", default=None, help="write the workbook to this path")
    cfp.add_argument(
        "--compare-actuals",
        action="store_true",
        dest="compare_actuals",
        help="show the QBO/Aspire position beside the manual figures",
    )
    cfp.add_argument("--json", action="store_true")

    cr = sub.add_parser(
        "cash-recon",
        help="weekly cash reconciliation: Aspire deposits vs QBO bank activity",
    )
    cr.add_argument(
        "--week-start",
        dest="week_start",
        default=None,
        help="Monday of the week to reconcile (YYYY-MM-DD). Omit for the last "
             "completed Monday-to-Sunday week.",
    )
    cr.add_argument(
        "--params",
        default=None,
        help="forecast snapshot: a YAML such as app/cashflow/2026-08-11.yml, or "
             "a CashFlow_Weekly_*.xlsx workbook straight from Dropbox",
    )
    cr.add_argument("--tab", default=None,
                    help="workbook tab to roll forward (default: the first, newest)")
    cr.add_argument(
        "--forecast-tab",
        dest="forecast_tab",
        default=None,
        help="workbook tab whose plan covers the reconciled week, for forecast vs "
             "actual (default: --tab)",
    )
    cr.add_argument(
        "--as-of",
        dest="as_of",
        default=None,
        help="date the workbook positions are taken at (YYYY-MM-DD), e.g. to line "
             "up with a tab prepared mid-week. Default: the week end.",
    )
    cr.add_argument(
        "--xlsx",
        nargs="?",
        const="",
        default=None,
        help="write the workbook in the CashFlow_Weekly layout: the rolled-forward "
             "snapshot plus a Recon tab. Without a path, writes "
             "app/out/CashFlow_Weekly_<M.D.YY>.xlsx",
    )
    cr.add_argument("--tolerance", type=float, default=1.00)
    cr.add_argument(
        "--match-days",
        dest="match_days",
        type=int,
        default=3,
        help="how many days apart the two systems may date the same deposit "
             "(default 3)",
    )
    cr.add_argument("--json", action="store_true")

    cfi = sub.add_parser(
        "cash-flow-import", help="read a CashFlow_Weekly workbook tab into a snapshot YAML"
    )
    cfi.add_argument("xlsx", help="CashFlow_Weekly_*.xlsx")
    cfi.add_argument("--tab", default=None, help="tab to read (default: the first)")
    cfi.add_argument("--out", default=None,
                     help="YAML to write (default: app/cashflow/<as-of>.yml)")

    apa = sub.add_parser(
        "ap-aging", help="vendor-level A/P aging with payment priority"
    )
    apa.add_argument("--xlsx", default=None, help="write the aging workbook")
    apa.add_argument("--html", default=None, help="write the priority report")
    apa.add_argument("--tolerance", type=float, default=1.00)
    apa.add_argument("--json", action="store_true")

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

    gw = sub.add_parser(
        "gold-workbook", help="export the qbo_gold views to one Excel workbook (needs AWS sign-in)"
    )
    gw.add_argument("--env", default="prod", choices=["prod", "dev"])
    gw.add_argument("--views", default=None,
                    help="comma list of gold views (default: every view except full gl_detail)")
    gw.add_argument("--out", default=None,
                    help="workbook path (default: app/out/QBO_Mart_<env>_<date>.xlsx)")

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
        "cash-recon": _cmd_cash_recon,
        "cash-flow-import": _cmd_cash_flow_import,
        "ap-aging": _cmd_ap_aging,
        "gold-workbook": _cmd_gold_workbook,
    }
    try:
        return handlers[args.command](args)
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
