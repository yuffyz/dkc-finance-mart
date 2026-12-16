"""Excel and HTML output for the A/P aging report.

Presentation only — all scoring lives in ap_aging.py. Shares the reporting
suite's stylesheet so an A/P page reads as the same document family as the A/R
risk report.

The workbook has two sheets because the two audiences differ: `Aging` is the
one-row-per-vendor schedule an accountant reconciles, `Detail` is the
one-row-per-bill listing someone works through when approving a payment run.
"""

from __future__ import annotations

import html
from pathlib import Path

from .ap_aging import (
    A1,
    A2,
    A3,
    B_1_30,
    B_31_60,
    B_61_90,
    B_91_PLUS,
    BUCKET_ORDER,
    CRITICAL,
    CURRENT_TIER,
    D1,
    D2,
    DUE_SOON_DAYS,
    HIGH,
    NOT_DUE,
    SEVERITY_ORDER,
    UNDATED,
    WATCH,
    ApAging,
    VendorAp,
    severity_for,
)
from .report_style import CSS

BUCKET_LABELS = {
    NOT_DUE: "Not due", B_1_30: "1–30", B_31_60: "31–60",
    B_61_90: "61–90", B_91_PLUS: "91+", UNDATED: "No due date",
}
SEVERITY_LABELS = {
    CRITICAL: "Critical", HIGH: "High", WATCH: "Watch", CURRENT_TIER: "Current",
}


def _money(value: float) -> str:
    return f"({abs(value):,.0f})" if value < 0 else f"{value:,.0f}"


def _esc(text) -> str:
    return html.escape(str(text if text is not None else ""))


# -- excel -----------------------------------------------------------------


def write_xlsx(aging: ApAging, path: str | Path) -> Path:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    money = '#,##0.00;(#,##0.00);"-"'
    bold = Font(bold=True)
    head_fill = PatternFill("solid", fgColor="EEF1EC")

    book = Workbook()

    # --- Aging: one row per vendor, bucket columns -----------------------
    sheet = book.active
    sheet.title = "Aging"
    buckets = [b for b in BUCKET_ORDER if b in aging.buckets]

    sheet["A1"] = "DKC Landscaping — Accounts Payable Aging"
    sheet["A1"].font = Font(bold=True, size=13)
    sheet["A2"] = f"As of {aging.reference_date}"
    sheet["A3"] = (f"{len(aging.bills)} open bills across "
                   f"{len(aging.vendors)} vendors")

    header_row = 5
    columns = ["Vendor", "Rating", "Bills"] + [BUCKET_LABELS[b] for b in buckets] \
        + ["Total", "Overdue", "Wtd days", "Oldest"]
    for col, label in enumerate(columns, start=1):
        cell = sheet.cell(row=header_row, column=col, value=label)
        cell.font = bold
        cell.fill = head_fill
        cell.alignment = Alignment(horizontal="right" if col > 2 else "left")

    r = header_row + 1
    for vendor in aging.vendors:
        sheet.cell(row=r, column=1, value=vendor.vendor)
        sheet.cell(row=r, column=2, value=SEVERITY_LABELS[vendor.severity])
        sheet.cell(row=r, column=3, value=vendor.bill_count)
        for offset, bucket in enumerate(buckets):
            sheet.cell(row=r, column=4 + offset,
                       value=vendor.by_bucket.get(bucket, 0.0) or None
                       ).number_format = money
        base = 4 + len(buckets)
        sheet.cell(row=r, column=base, value=vendor.total).number_format = money
        sheet.cell(row=r, column=base + 1, value=vendor.overdue).number_format = money
        sheet.cell(row=r, column=base + 2,
                   value=vendor.weighted_days or None).number_format = "0"
        sheet.cell(row=r, column=base + 3, value=vendor.oldest_days)
        r += 1

    # Totals row, as a formula so the sheet stays live if someone edits it.
    first, last = header_row + 1, r - 1
    sheet.cell(row=r, column=1, value="TOTAL").font = bold
    sheet.cell(row=r, column=3, value=f"=SUM(C{first}:C{last})").font = bold
    for offset in range(len(buckets) + 2):
        col = get_column_letter(4 + offset)
        cell = sheet.cell(row=r, column=4 + offset,
                          value=f"=SUM({col}{first}:{col}{last})")
        cell.number_format = money
        cell.font = bold

    # Reconciliation block: the bill subledger against the GL control account,
    # with parked sub-accounts shown separately rather than folded in.
    r += 2
    sheet.cell(row=r, column=1, value="Reconciliation to the general ledger").font = bold
    r += 1
    sheet.cell(row=r, column=1, value="Open bills (this schedule)")
    sheet.cell(row=r, column=4, value=aging.total).number_format = money
    r += 1
    if aging.gl_ap_account is not None:
        sheet.cell(row=r, column=1, value="QBO Accounts Payable account")
        sheet.cell(row=r, column=4, value=aging.gl_ap_account).number_format = money
        r += 1
        sheet.cell(row=r, column=1, value="Variance")
        sheet.cell(row=r, column=4, value=aging.variance).number_format = money
        r += 1
    for name, amount in aging.gl_excluded.items():
        sheet.cell(row=r, column=1, value=f"{name} (excluded — no bills)")
        sheet.cell(row=r, column=4, value=amount).number_format = money
        r += 1

    sheet.column_dimensions["A"].width = 46
    sheet.column_dimensions["B"].width = 11
    for offset in range(len(columns) - 2):
        sheet.column_dimensions[get_column_letter(3 + offset)].width = 13
    sheet.freeze_panes = sheet.cell(row=header_row + 1, column=1)

    # --- Detail: one row per bill ---------------------------------------
    detail = book.create_sheet("Detail")
    fields = ["vendor", "doc_number", "txn_date", "due_date", "days_overdue",
              "bucket", "total", "balance", "source", "receipt_number", "bill_id"]
    labels = ["Vendor", "Doc #", "Bill date", "Due date", "Days overdue",
              "Bucket", "Amount", "Open balance", "Source", "Aspire receipt", "QBO id"]
    for col, label in enumerate(labels, start=1):
        cell = detail.cell(row=1, column=col, value=label)
        cell.font = bold
        cell.fill = head_fill
    for row_index, bill in enumerate(
        sorted(aging.bills, key=lambda b: (b.vendor, b.due_date or "")), start=2
    ):
        data = bill.as_row()
        for col, key in enumerate(fields, start=1):
            value = data[key]
            if key in ("total", "balance"):
                cell = detail.cell(row=row_index, column=col, value=float(value))
                cell.number_format = money
            else:
                detail.cell(row=row_index, column=col, value=value)
    detail.column_dimensions["A"].width = 46
    for col in "BCDEFGHIJK":
        detail.column_dimensions[col].width = 14
    detail.freeze_panes = "A2"

    book.save(path)
    return path


# -- html ------------------------------------------------------------------


def _vendor_card(vendor: VendorAp) -> str:
    facts = [
        f"<span><b class='num'>{vendor.bill_count}</b> bill"
        f"{'s' if vendor.bill_count != 1 else ''}</span>",
        f"<span>overdue <b class='num'>{_money(vendor.overdue)}</b></span>",
        f"<span>weighted age <b class='num'>{vendor.weighted_days:.0f}</b> days</span>",
    ]
    if vendor.oldest_days is not None and vendor.oldest_days > 0:
        facts.append(f"<span>oldest <b class='num'>{vendor.oldest_days}</b> days</span>")
    if vendor.bill_count > 1:
        facts.append(f"<span>avg <b class='num'>{_money(vendor.average_bill)}</b></span>")
    if vendor.aspire_bills:
        facts.append(
            f"<span><b class='num'>{vendor.aspire_bills}</b>/"
            f"{vendor.bill_count} from Aspire</span>")

    chips = "".join(
        f"<span class='bk{' hot' if b == B_91_PLUS else ''}'>{BUCKET_LABELS[b]} "
        f"<b class='num'>{_money(vendor.by_bucket[b])}</b></span>"
        for b in BUCKET_ORDER if vendor.by_bucket.get(b)
    )
    actions = "".join(f"<li>{_esc(s)}</li>" for s in vendor.suggestions)
    return f"""<article class="account {vendor.severity}">
  <div class="acct-head">
    <span class="name">{_esc(vendor.vendor)}</span>
    <span class="chip {vendor.severity}">{SEVERITY_LABELS[vendor.severity]}</span>
    <span class="amt num">{_money(vendor.total)}</span>
  </div>
  <div class="facts">{''.join(facts)}</div>
  <div class="buckets">{chips}</div>
  <ul class="actions">{actions}</ul>
</article>"""


def render(aging: ApAging, limit_detail: int = 20) -> str:
    detailed = [v for v in aging.vendors
                if v.severity in (CRITICAL, HIGH)][:limit_detail]
    names = {v.vendor for v in detailed}
    tail = [v for v in aging.vendors if v.vendor not in names]
    count, amount = aging.actionable
    total = aging.total or 1.0

    recon = ""
    if aging.gl_ap_account is not None:
        verdict = "ties" if aging.tied else f"variance {_money(aging.variance or 0)}"
        recon = (f"<span class='badge info'>A/P account "
                 f"{_money(aging.gl_ap_account)} — {_esc(verdict)}</span>")

    excluded_note = ""
    if aging.gl_excluded:
        parts = "; ".join(f"{_esc(k)} {_money(v)}" for k, v in aging.gl_excluded.items())
        excluded_note = (
            f"<p><strong>Not in this schedule:</strong> {parts}. That balance holds no "
            "bills — it is a journal-entry sub-account for a parked item, so it "
            "cannot be aged by due date and is excluded from payment planning. It is "
            "the reason A/P on the balance sheet exceeds the total below.</p>")

    band = f"""<div class="band">
  <div class="stat"><span class="eyebrow">Open A/P</span>
    <span class="v num">{_money(aging.total)}</span>
    <span class="m">{len(aging.bills)} bills · {len(aging.vendors)} vendors</span></div>
  <div class="stat"><span class="eyebrow">Overdue</span>
    <span class="v num">{_money(aging.overdue)}</span>
    <span class="m">{aging.overdue / total:.0%} of open A/P</span></div>
  <div class="stat flag"><span class="eyebrow">Over 90 days</span>
    <span class="v num">{_money(aging.over_90)}</span>
    <span class="m">{aging.over_90 / total:.0%} of open A/P</span></div>
  <div class="stat"><span class="eyebrow">Due within {DUE_SOON_DAYS} days</span>
    <span class="v num">{_money(aging.due_soon)}</span>
    <span class="m">feeds this week's Bills to Pay</span></div>
</div>"""

    legend = " ".join(
        f"<span class='chip {s}'>{SEVERITY_LABELS[s]} {aging.counts[s]}</span>"
        for s in SEVERITY_ORDER if aging.counts[s]
    )

    matrix_rows = ""
    for label, probe_days in ((f"{D1}+ days", D1), (f"{D2}–{D1 - 1}", D2),
                              (f"1–{D2 - 1}", 1)):
        cells = ""
        for probe_amount in (A1, A2, A3, 100.0):
            sev = severity_for(probe_amount, probe_days)
            cells += f"<td><span class='chip {sev}'>{SEVERITY_LABELS[sev]}</span></td>"
        matrix_rows += f"<tr><td class='axis'>{label}</td>{cells}</tr>"

    bucket_rows = "".join(
        f"<tr><td>{BUCKET_LABELS[b]}</td><td class='num'>{c}</td>"
        f"<td class='num'>{_money(a)}</td>"
        f"<td class='num'>{a / total:.1%}</td></tr>"
        for b, (c, a) in aging.buckets.items()
    )

    tail_rows = "".join(
        f"<tr><td>{_esc(v.vendor)}</td>"
        f"<td><span class='chip {v.severity}'>{SEVERITY_LABELS[v.severity]}</span></td>"
        f"<td class='num'>{_money(v.total)}</td>"
        f"<td class='num'>{_money(v.overdue)}</td>"
        f"<td class='num'>{v.weighted_days:.0f}</td>"
        f"<td class='num'>{v.bill_count}</td></tr>"
        for v in tail
    )

    return f"""<title>DKC A/P Aging — as of {_esc(aging.reference_date)}</title>
<style>{CSS}</style>
<div class="wrap">
  <header>
    <span class="eyebrow">DKC Landscaping and Lawn Maintenance Service</span>
    <h1>Accounts payable aging and payment priority</h1>
    <span class="sub num">As of {_esc(aging.reference_date)} · open bills from QuickBooks Online</span>
    {recon}
  </header>

  <section>
    <h2>Position</h2>
    {band}
    {excluded_note}
  </section>

  <section>
    <h2>How vendors are rated</h2>
    <div class="method">
      <p>Severity here measures the cost of <em>not</em> paying — strained
      suppliers, halted deliveries, late fees — so it combines overdue dollars
      with dollar-weighted days overdue. It is the mirror of the A/R rating, but
      the actions differ in kind: a receivable you chase, a payable you pay,
      negotiate, or dispute.</p>
      <div class="scroll">
        <table class="matrix">
          <thead><tr><th>Weighted age ↓ / Overdue →</th>
            <th>{_money(A1)}+</th><th>{_money(A2)}+</th>
            <th>{_money(A3)}+</th><th>under {_money(A3)}</th></tr></thead>
          <tbody>{matrix_rows}</tbody>
        </table>
      </div>
      <div style="display:flex;flex-wrap:wrap;gap:.4rem">{legend}</div>
    </div>
  </section>

  <section style="display:flex;flex-direction:column;gap:1rem">
    <h2>Aging summary</h2>
    <div class="scroll">
      <table class="tail">
        <thead><tr><th>Bucket</th><th>Bills</th><th>Balance</th><th>Share</th></tr></thead>
        <tbody>{bucket_rows}</tbody>
        <tfoot><tr><td>Total</td><td class="num">{len(aging.bills)}</td>
          <td class="num">{_money(aging.total)}</td><td class="num">100.0%</td></tr></tfoot>
      </table>
    </div>
  </section>

  <section style="display:flex;flex-direction:column;gap:1rem">
    <h2>Payment priority — {len(detailed)} vendors</h2>
    <p>Every vendor rated critical or high, ranked by overdue exposure and age
    combined. {count} vendors carry {_money(amount)} needing a decision.</p>
    {''.join(_vendor_card(v) for v in detailed)}
  </section>

  <section style="display:flex;flex-direction:column;gap:1rem">
    <h2>Everything else — {len(tail)} vendors</h2>
    <div class="scroll">
      <table class="tail">
        <thead><tr><th>Vendor</th><th>Rating</th><th>Open</th>
          <th>Overdue</th><th>Wtd days</th><th>Bills</th></tr></thead>
        <tbody>{tail_rows}</tbody>
      </table>
    </div>
  </section>

  <footer>
    <span>Source: open QuickBooks Online bills, realm 123146065192254. Aspire
    pushes each approved receipt into QuickBooks as its own bill, so QuickBooks is
    the payables subledger — the reverse of A/R, where Aspire holds the detail.</span>
    <span>Bills marked Aspire carry a receipt reference in the memo; the rest were
    entered directly in QuickBooks.</span>
  </footer>
</div>"""


def write_html(aging: ApAging, path: str | Path, limit_detail: int = 20) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render(aging, limit_detail=limit_detail))
    return path
