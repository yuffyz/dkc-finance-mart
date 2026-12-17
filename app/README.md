# App: the dkc_finance_mart package and the QBO ↔ Aspire reconciliation

`app/` holds the whole Python package (`app/src/dkc_finance_mart`: connectors,
the ingestion code the Glue jobs run, and the analytics) plus the CLI's inputs
(`cashflow/`) and outputs (`out/`). The pipeline side is documented in
[`pipeline/README.md`](../pipeline/README.md); this page is the reconciliation
workflow.


Reconciliation extracts and reports for DKC Landscaping: QuickBooks Online
against Aspire. These run on demand from a laptop (or a scheduler) through the
`dkc_finance_mart.cli` command, calling the live QBO and Aspire APIs. Setup,
credentials and the one-time QBO authorization are in the
[main README](../README.md#setup).

| Path | What |
|---|---|
| `app/src/dkc_finance_mart/analytics/` | the extracts and report writers (`over_under`, `ar_rollforward`, `ar_aging`, `ar_risk`, `ap_aging`, `ap_receipts`, `cash_flow`, `cash_recon`, …) |
| `app/src/dkc_finance_mart/cli.py` | the command line (`doctor`, `over-under`, `cash-recon`, …) |
| `app/src/dkc_finance_mart/pipeline/`, `connectors/` | ingestion code and API clients, shared with the data pipeline |
| `app/cashflow/` | cash-flow forecast snapshots (YAML), e.g. `2026-08-11.yml` |
| `app/out/` | generated workbooks, HTML and CSV (git-ignored) |
| `tests/analytics/` | tests for the extracts, fixtures only, no network |

## The one thing to understand first


Aspire's Accounting Sync is configured with **Export Revenue Type = Earned**, and
it posts a **monthly summary journal entry** into QBO under a dummy customer
("Aspire System"). Consequences:

- **QBO holds no individual Aspire invoices.** A live probe of the QBO API for
  Jan–Jul 2026 returns **zero invoices** and no customer sales. Invoice-level
  matching between the systems is not possible and never will be.
- **QB revenue and Aspire invoiced revenue are different quantities.** QB gets
  *earned* revenue; Aspire invoices what was *billed*. The difference is parked
  in the QBO account `Over/Under Aspire` on purpose.

So reconciliation happens on three axes, not one:

| Axis | QB side | Aspire side |
|---|---|---|
| A/R roll-forward | A/R balance movement | invoices less payments/credits |
| **Earned vs invoiced** | `Over/Under Aspire` movement | `RevenueVariances` |
| Cost / AP | `Bill`, `Inventory Holding-*` | `Receipts`, `ReceiptItems` |

All three are implemented, plus an invoice-level A/R aging that substantiates the
control balance. See **Usage** below.


## Usage


```bash
PYTHONPATH=app/src python -m dkc_finance_mart.cli doctor           # credentials + connectivity
PYTHONPATH=app/src python -m dkc_finance_mart.cli over-under 2026-01
PYTHONPATH=app/src python -m dkc_finance_mart.cli over-under 2026-01 --json --tolerance 5
```

`doctor` is the end-to-end check: it refreshes a token, resolves the
`Over/Under Aspire` account in QBO, and probes Aspire. It needs a stored refresh
token, so run `authorize` first.

`over-under` exits **0** on a tie, **2** on a variance, so a scheduler can gate
on it.

### The QBO mart in Excel (`gold-workbook`)

```bash
aws login --profile dkc                                          # AWS sign-in, not the QBO token
PYTHONPATH=app/src python -m dkc_finance_mart.cli gold-workbook      # ~2 min
open app/out/QBO_Mart_prod_$(date +%F).xlsx
```

Exports the `qbo_gold` views built by the data pipeline (GL detail for the
current and prior year, monthly trial balance, AR/AP open items, cash activity,
over/under by month, invoices, bills, payments, deposits, customers, vendors,
accounts, the TB tie check, and the Aspire-vs-QBO tie-outs: a monthly summary
plus over/under, A/R roll-forward, receipts vs bills and deposits) to one
workbook, one Excel table per sheet,
typed so PivotTables work directly. Pick sheets with
`--views trial_balance_monthly,ar_open_items`; `--views gl_detail` adds all GL
history (~420k rows). Re-run to refresh. The data is as of the pipeline's last
05:00 run; the AR/AP sheets are as of the last 07:00 report snapshot (yesterday).

### Verify the sign convention on the first run

QBO reports liability balances positive-when-credit. Aspire's
`RevenueVariance.Adjustment` sign convention is **not documented in the Swagger**,
so it is applied through `aspire_adjustment_sign` in `config/accounts.yml` and
both raw figures are always printed.

If the first run reports a variance of roughly twice the expected magnitude and
prints `Sides are equal and opposite`, flip that value to `-1` and note why in
the commit message. This is the one calibration the code cannot do for you.

### Weekly cash reconciliation

```bash
PYTHONPATH=app/src python -m dkc_finance_mart.cli cash-recon                          # last completed Mon–Sun week
PYTHONPATH=app/src python -m dkc_finance_mart.cli cash-recon --week-start 2026-09-21 \
  --params app/cashflow/2026-08-11.yml                          # + forecast vs actual
```

`cash-flow` is the forecast. `cash-recon` reports what actually happened in the
week and whether Aspire and QuickBooks agree about it:

| Leg | Compares | A break means |
|---|---|---|
| Deposits | each Aspire `BankDeposit` to one QBO `Deposit` of the same amount (±3 days) | an Aspire deposit was sent to accounting and never landed |
| Bank roll | QBO opening balance + GeneralLedger lines vs closing balance, per `accounts.bank` | the ledger read is incomplete, so figures built from it are too |
| Forecast | planned collections and bills for the snapshot week vs actual receipts and disbursements | nothing: this leg is informational |

Deposits dated across the week boundary are reported as **timing**, and QBO
deposits with no Aspire origin (loan draws, legacy customers) are listed as
**QBO only** for review. Neither fails the run. An Aspire deposit with no
`DateSentToAccounting` is reported as **pending**, not as missing. Transfers
between the configured bank accounts are left out of the forecast comparison.

`--xlsx [PATH]` writes a workbook in the `CashFlow_Weekly_*.xlsx` layout
(default `app/out/CashFlow_Weekly_<M.D.YY>.xlsx`) with two tabs:

- **`M.D.YY`**: the next snapshot, cell-for-cell in the source layout (labels
  in column A, blue inputs, live `SUM` / surplus formulas). Cash, cards and LOCs
  come from the week-end QBO balance sheet and total A/R from Aspire. Weeks
  that have started are dropped and the rest are renumbered. Each derived input
  has a cell comment naming its source. The Monthly A/R split and Chase Ink
  have no system of record, so they are carried from the snapshot and flagged.
- **`Recon M.D.YY`**: forecast vs actual, planned bills beside payments made,
  the deposit tie and the bank roll, with totals and variances as formulas.

`--params` also takes a workbook straight from Dropbox
(`/Main/Finance_Accounting/Cash_Flow/`): `--tab` picks the tab to roll forward,
`--forecast-tab` the earlier tab that planned the reconciled week, and
`--as-of` dates the positions to line up with a tab prepared mid-week. With a
snapshot given, the run prints each generated header input beside the prepared
one. `cash-flow-import BOOK.xlsx --tab 9.25.26` saves a tab as a snapshot YAML.

Deposits are joined on the Aspire BankDepositID, which the sync writes into
`DepositLineDetail.CheckNum` on each QBO deposit line. One QBO bank deposit
usually batches several Aspire deposits plus payments entered in QBO directly.

`cash-flow --xlsx` uses the same writer; a test diffs its output against the
8.11.26 tab of the real workbook when that file is present.

Exit codes: **0** tied, **2** a deposit is missing or a bank roll has a gap,
**3** tied apart from deposits not yet sent, so a scheduler retries instead of
alerting. To run it weekly, schedule it for Monday morning with no
`--week-start`.

On the first live run, check that each bank roll shows `unexplained 0.00`. The
GeneralLedger column parsing is covered by fixtures but has not yet been run
against the live report.


## Design notes

**The tie-out is three-way on purpose.** Aspire adjustment vs QB balance movement
is the reconciliation; QB balance movement vs QB journal-entry lines localises a
break. If the balance moved more than the journal entries explain, something
other than the Aspire posting touched the account — a manual reclass, a
misapplied payment — and that is a different investigation from a subledger
disagreement. Two numbers would only tell you that something is wrong.

**A missing account raises rather than returning zero.** If someone renames
`Over/Under Aspire` in QBO, the extract fails loudly instead of reading a zero
balance and quietly tying.


## Known exclusions


`Contingent Liabilities` (189,226.74 at 6/30/2026) is an AP sub-account holding
what appears to be a parked Tree-Ex dispute — it equals that vendor's entire 91+
aging bucket exactly, and has no matching Aspire receipts. It is listed under
`exclusions` in the config and must be carved out of any AP tie-out.


## Not yet built

Gold views / Excel access over the warehouse (see `pipeline/README.md`, "Not
built yet"). Once they exist, these extracts can read QBO from Athena instead of
the live API. `DKC/dev/aspire_api/aspire_report.py` already has a
`reconcile YYYY-MM` command covering the A/R roll-forward interactively, which is
worth folding in rather than rewriting.
