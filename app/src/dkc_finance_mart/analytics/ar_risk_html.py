"""HTML rendering for the A/R risk report.

Presentation only — all scoring lives in ar_risk.py so it can be tested without
parsing markup. The page is a working document: scanned to decide who to call,
not read top to bottom, so the summary comes before the detail and severity is
encoded in form as well as number.
"""

from __future__ import annotations

import html
from pathlib import Path

from .ar_aging import (
    B_1_30,
    B_31_60,
    B_61_90,
    B_91_PLUS,
    CREDIT,
    CURRENT,
    ArAging,
)
from .report_style import CSS
from .ar_risk import (
    A1,
    A2,
    A3,
    CRITICAL,
    CREDIT_TIER,
    CURRENT_TIER,
    D1,
    D2,
    D3,
    HIGH,
    SEVERITY_ORDER,
    WATCH,
    CustomerRisk,
    score_customers,
    summarize,
)

BUCKET_COLUMNS = [CURRENT, B_1_30, B_31_60, B_61_90, B_91_PLUS, CREDIT]
BUCKET_LABELS = {
    CURRENT: "Current", B_1_30: "1–30", B_31_60: "31–60",
    B_61_90: "61–90", B_91_PLUS: "91+", CREDIT: "Credit",
}
SEVERITY_LABELS = {
    CRITICAL: "Critical", HIGH: "High", WATCH: "Watch",
    CURRENT_TIER: "Current", CREDIT_TIER: "Credit",
}



def _money(value: float) -> str:
    if value < 0:
        return f"({abs(value):,.0f})"
    return f"{value:,.0f}"


def _esc(text) -> str:
    return html.escape(str(text if text is not None else ""))


def _account_card(risk: CustomerRisk) -> str:
    facts = [
        f"<span><b class='num'>{risk.invoice_count}</b> invoice"
        f"{'s' if risk.invoice_count != 1 else ''}</span>",
        f"<span>past due <b class='num'>{_money(risk.past_due)}</b></span>",
        f"<span>weighted age <b class='num'>{risk.weighted_days:.0f}</b> days</span>",
    ]
    if risk.oldest_days is not None and risk.oldest_days > 0:
        facts.append(f"<span>oldest <b class='num'>{risk.oldest_days}</b> days</span>")
    if risk.share_of_book >= 0.01:
        facts.append(
            f"<span><b class='num'>{risk.share_of_book:.1%}</b> of book</span>"
        )

    chips = []
    for bucket in BUCKET_COLUMNS:
        amount = risk.by_bucket.get(bucket)
        if not amount:
            continue
        hot = " hot" if bucket == B_91_PLUS else ""
        chips.append(
            f"<span class='bk{hot}'>{BUCKET_LABELS[bucket]} "
            f"<b class='num'>{_money(amount)}</b></span>"
        )

    actions = "".join(f"<li>{_esc(s)}</li>" for s in risk.suggestions)
    return f"""<article class="account {risk.severity}">
  <div class="acct-head">
    <span class="name">{_esc(risk.customer)}</span>
    <span class="chip {risk.severity}">{SEVERITY_LABELS[risk.severity]}</span>
    <span class="amt num">{_money(risk.total)}</span>
  </div>
  <div class="facts">{''.join(facts)}</div>
  <div class="buckets">{''.join(chips)}</div>
  <ul class="actions">{actions}</ul>
</article>"""


def render(aging: ArAging, limit_detail: int = 24) -> str:
    risks = score_customers(aging)
    stats = summarize(risks)
    detailed = [r for r in risks if r.severity in (CRITICAL, HIGH)][:limit_detail]
    detailed_names = {r.customer for r in detailed}
    tail = [r for r in risks if r.customer not in detailed_names]

    period = aging.as_of or aging.reference_date
    total = aging.total or 1.0

    not_closed = ""
    if aging.period_not_closed:
        not_closed = (
            "<span class='badge'>Control tie deferred — "
            "Aspire export not yet posted</span>"
        )
    elif aging.control_total is not None:
        verdict = "ties" if aging.tied else f"variance {_money(aging.variance or 0)}"
        not_closed = (
            f"<span class='badge'>QBO control {_money(aging.control_total)} — "
            f"{_esc(verdict)}</span>"
        )

    band = f"""<div class="band">
  <div class="stat"><span class="eyebrow">Open A/R</span>
    <span class="v num">{_money(aging.total)}</span>
    <span class="m">{len(aging.invoices)} invoices · {stats['customers']} customers</span></div>
  <div class="stat"><span class="eyebrow">Past due</span>
    <span class="v num">{_money(aging.past_due)}</span>
    <span class="m">{aging.past_due / total:.0%} of open A/R</span></div>
  <div class="stat flag"><span class="eyebrow">Over 90 days</span>
    <span class="v num">{_money(aging.over_90)}</span>
    <span class="m">{aging.over_90 / total:.0%} of open A/R</span></div>
  <div class="stat"><span class="eyebrow">Needs action</span>
    <span class="v num">{_money(stats['actionable_amount'])}</span>
    <span class="m">{stats['actionable']} accounts rated critical or high</span></div>
</div>"""

    legend = " ".join(
        f"<span class='chip {s}'>{SEVERITY_LABELS[s]} "
        f"{stats['counts'][s]} · {_money(stats['amounts'][s])}</span>"
        for s in SEVERITY_ORDER if stats["counts"][s]
    )

    matrix_rows = ""
    for age_label, age_key in (
        (f"{D1}+ days", "D1"), (f"{D2}–{D1 - 1}", "D2"),
        (f"{D3}–{D2 - 1}", "D3"), (f"under {D3}", "D4"),
    ):
        cells = ""
        for exp_key in ("A1", "A2", "A3", "A4"):
            from .ar_risk import severity_for
            probe_amount = {"A1": A1, "A2": A2, "A3": A3, "A4": 100.0}[exp_key]
            probe_days = {"D1": D1, "D2": D2, "D3": D3, "D4": 0}[age_key]
            sev = severity_for(probe_amount, probe_days, probe_amount)
            cells += f"<td><span class='chip {sev}'>{SEVERITY_LABELS[sev]}</span></td>"
        matrix_rows += f"<tr><td class='axis'>{age_label}</td>{cells}</tr>"

    tail_rows = "".join(
        f"<tr><td>{_esc(r.customer)}</td>"
        f"<td><span class='chip {r.severity}'>{SEVERITY_LABELS[r.severity]}</span></td>"
        f"<td class='num'>{_money(r.total)}</td>"
        f"<td class='num'>{_money(r.past_due)}</td>"
        f"<td class='num'>{r.weighted_days:.0f}</td>"
        f"<td class='num'>{r.invoice_count}</td></tr>"
        for r in tail
    )

    return f"""<title>DKC A/R Risk — as of {_esc(period)}</title>
<style>{CSS}</style>
<div class="wrap">
  <header>
    <span class="eyebrow">DKC Landscaping and Lawn Maintenance Service</span>
    <h1>Accounts receivable risk and collection actions</h1>
    <span class="sub num">As of {_esc(period)} · reconstructed from Aspire invoice detail</span>
    {not_closed}
  </header>

  <section>
    <h2>Position</h2>
    {band}
  </section>

  <section>
    <h2>How accounts are rated</h2>
    <div class="method">
      <p>Dollars and days each rank a book differently, so severity comes from
      both. Exposure is past-due dollars; age is the <em>dollar-weighted</em> days
      past due, so one stale small invoice cannot make a healthy relationship look
      aged.</p>
      <div class="scroll">
        <table class="matrix">
          <thead><tr><th>Weighted age ↓ / Exposure →</th>
            <th>{_money(A1)}+</th><th>{_money(A2)}+</th>
            <th>{_money(A3)}+</th><th>under {_money(A3)}</th></tr></thead>
          <tbody>{matrix_rows}</tbody>
        </table>
      </div>
      <div style="display:flex;flex-wrap:wrap;gap:.4rem">{legend}</div>
    </div>
  </section>

  <section style="display:flex;flex-direction:column;gap:1rem">
    <h2>Worklist — {len(detailed)} accounts, in priority order</h2>
    <p>Every account rated critical or high, ranked by exposure and age combined.
    Actions come from the shape of each balance, not its size alone.</p>
    {''.join(_account_card(r) for r in detailed)}
  </section>

  <section style="display:flex;flex-direction:column;gap:1rem">
    <h2>Everything else — {len(tail)} accounts</h2>
    <p>Rated watch, current, or carrying a credit. No individual action proposed;
    the full per-invoice listing is in the companion CSV.</p>
    <div class="scroll">
      <table class="tail">
        <thead><tr><th>Customer</th><th>Rating</th><th>Open</th>
          <th>Past due</th><th>Wtd days</th><th>Inv</th></tr></thead>
        <tbody>{tail_rows}</tbody>
      </table>
    </div>
  </section>

  <footer>
    <span>Source: Aspire invoice detail; control balance from QuickBooks Online
    realm 123146065192254. QuickBooks holds Aspire A/R as one balance on a single
    dummy customer and cannot produce this breakdown.</span>
    <span>Credits are held out of the aging buckets rather than netted into 91+,
    so past-due and over-90 figures reflect genuine customer obligations.</span>
  </footer>
</div>"""


def write_html(aging: ArAging, path: str | Path, limit_detail: int = 24) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render(aging, limit_detail=limit_detail))
    return path
