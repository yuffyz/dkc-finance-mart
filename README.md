# dkc-finance-mart

Reconciliation extracts for DKC Landscaping: QuickBooks Online against Aspire.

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
control balance. See **The four extracts** below.

## Setup

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
export PYTHONPATH=src
```

### Credentials

Store the four secrets in the macOS Keychain — encrypted at rest, and nothing
sensitive lands in a dotfile or in shell history. `-w` with no value prompts
without echoing. Run these in your own terminal:

```bash
# first time
security add-generic-password -a "$USER" -s qbo_client_id -w
security add-generic-password -a "$USER" -s qbo_client_secret -w
security add-generic-password -a "$USER" -s aspire_client_id -w
security add-generic-password -a "$USER" -s aspire_secret -w

# to change a value later, add -U to update in place
security add-generic-password -U -a "$USER" -s qbo_client_secret -w
```

Then add these lookups to `~/.zshrc`. They hold no secrets, only Keychain
references:

```bash
export QBO_CLIENT_ID="$(security find-generic-password -a "$USER" -s qbo_client_id -w 2>/dev/null)"
export QBO_CLIENT_SECRET="$(security find-generic-password -a "$USER" -s qbo_client_secret -w 2>/dev/null)"
export ASPIRE_CLIENT_ID="$(security find-generic-password -a "$USER" -s aspire_client_id -w 2>/dev/null)"
export ASPIRE_SECRET="$(security find-generic-password -a "$USER" -s aspire_secret -w 2>/dev/null)"
```

Each must be a **single line**. A split assignment —

```bash
export ASPIRE_SECRET
="value"                 # WRONG
```

— exports the variable *empty* and leaves an orphan line that zsh parses as a
command. This has bitten this project once; the symptom is an empty credential
and a shell startup error rather than anything the code can report.

`~/.zshrc` is read at shell startup, so after changing a value open a new tab or
`exec zsh` — an existing shell still holds the old one.

Verify without printing the values:

```bash
for v in QBO_CLIENT_ID QBO_CLIENT_SECRET ASPIRE_CLIENT_ID ASPIRE_SECRET; do
  printf '%s: %d chars, starts %.4s…\n' "$v" "${#${(P)v}}" "${(P)v}"
done
```

**QBO keys must be the Production pair.** Realm `123146065192254` is a real
company; Development/sandbox keys cannot authorize it.

## Authorization — one time, needs a browser

OAuth2 has no headless first step. A human authorizes once to mint a refresh
token; everything after that runs unattended until the 100-day clock expires.

### Prerequisites at developer.intuit.com

**Redirect URIs are per-environment.** Keys & Credentials has separate
Development and Production sections, each with its own Redirect URIs list.
Registering under Development does nothing for Production — this is the single
most common cause of a failed authorize.

Under **Production** → Redirect URIs, register exactly:

```
https://quantumdev.us/qbo/callback
```

No trailing slash. `quantumdev.us` 301-redirects this to `/qbo/callback/` and the
query string survives the hop (verified 2026-08-12), so the code arrives intact.
Do not register `http://localhost:...` on Production — it is unnecessary and may
be rejected outright.

The four pages backing the Intuit app profile (launch, connect, disconnect,
callback) are deployed to `quantumdev.us`. Only `/qbo/callback` does real work:
it reads `code`, `realmId` and `state` from the query string and displays them
for copying. It transmits nothing.

### Run it

```bash
python -m dkc_finance_mart.cli authorize --manual \
  --redirect-uri https://quantumdev.us/qbo/callback
```

`--manual` is required whenever the redirect URI is a public HTTPS URL, because
nothing local can serve that redirect. The command refuses to run without it
rather than letting Intuit reject the request.

1. A browser opens to Intuit. Sign in and pick the company.
2. Intuit redirects to `/qbo/callback`, which shows the code, realm ID and state.
3. Paste the **state** at the prompt (cross-checks against what the CLI
   generated), then the **code**.
4. The refresh token is exchanged and stored. It is never printed.

Confirm the reported realm is `123146065192254`. Anything else means the wrong
company was authorized.

The authorization code is single-use and expires in roughly 10 minutes — if you
pause partway through, start over rather than reusing it.

### When it fails

| Symptom | Cause |
|---|---|
| `redirect_uri ... is invalid` **in the browser** | The URI is not in the **Production** list, or you ran a bare `authorize`, which sends the localhost default |
| `invalid_grant` **after approving** | The URI registered and the URI sent differ — compare byte for byte: scheme, host, port, path, trailing slash, case |
| `invalid_client` / 401 | Wrong or swapped client ID and secret |
| `is not a localhost URL` | The command's own guard — add `--manual` |

A useful distinction: the first is Intuit rejecting the *authorize request*; the
second is Intuit rejecting the *code exchange*. Same root cause, different stage,
which is why the redirect URI is threaded through the code as one value rather
than typed in two places.

To sanity-check the credentials without a refresh token, post a deliberately
invalid one. `invalid_grant` means the client ID and secret were accepted and
only the token was bad; `invalid_client` means the credentials themselves failed:

```bash
curl -s -X POST https://oauth.platform.intuit.com/oauth2/v1/tokens/bearer \
  -u "$QBO_CLIENT_ID:$QBO_CLIENT_SECRET" -H 'Accept: application/json' \
  -d grant_type=refresh_token -d refresh_token=probe
```

## Running the CLI

### Every session

The package is not installed, so `PYTHONPATH` must point at `src/`. Credentials
come from the environment — if the Keychain exports are in your `~/.zshrc` they
are already present in an interactive shell; the block below is what a cron job
or a fresh non-login shell needs.

```bash
cd /path/to/dkc-finance-mart
source .venv/bin/activate
export PYTHONPATH=src

export QBO_CLIENT_ID="$(security find-generic-password -a "$USER" -s qbo_client_id -w)"
export QBO_CLIENT_SECRET="$(security find-generic-password -a "$USER" -s qbo_client_secret -w)"
export ASPIRE_CLIENT_ID="$(security find-generic-password -a "$USER" -s aspire_client_id -w)"
export ASPIRE_SECRET="$(security find-generic-password -a "$USER" -s aspire_secret -w)"
```

Then always invoke as a module — `python src/dkc_finance_mart/cli.py` will fail on
the relative imports:

```bash
python -m dkc_finance_mart.cli <command> [options]
python -m dkc_finance_mart.cli --help          # list commands
python -m dkc_finance_mart.cli ar-aging --help # options for one command
```

Add `-v` before the command for INFO logging (token refreshes, QBO retries):

```bash
python -m dkc_finance_mart.cli -v ap-receipts 2026-05
```

### Commands

```bash
# One-time setup. Needs a browser; mints the refresh token.
python -m dkc_finance_mart.cli authorize --manual \
    --redirect-uri https://quantumdev.us/qbo/callback

# Check credentials and connectivity. Run this first when something breaks.
python -m dkc_finance_mart.cli doctor

# Invoice-level A/R aging by customer.
python -m dkc_finance_mart.cli ar-aging
python -m dkc_finance_mart.cli ar-aging --csv out/aging.csv --top 20
python -m dkc_finance_mart.cli ar-aging --as-of 2026-06-30      # ties to QBO

# A/R roll-forward for one period.
python -m dkc_finance_mart.cli ar-rollforward 2026-01
python -m dkc_finance_mart.cli ar-rollforward 2026-01 --as-of 2026-07-18

# Receipt-to-bill matching, transaction level.
python -m dkc_finance_mart.cli ap-receipts 2026-05
python -m dkc_finance_mart.cli ap-receipts 2026-05 --tolerance 0.05

# Earned vs invoiced against the Over/Under plug account.
python -m dkc_finance_mart.cli over-under 2026-01

# Weekly cash-flow forecast in the CashFlow_Weekly format.
python -m dkc_finance_mart.cli cash-flow --params config/cashflow/2026-08-11.yml
python -m dkc_finance_mart.cli cash-flow --params config/cashflow/2026-08-11.yml \
    --xlsx out/CashFlow_Weekly.xlsx --compare-actuals
```

### Common options

| Option | Applies to | Effect |
|---|---|---|
| `--json` | all extracts | full structured payload instead of the text report |
| `--tolerance` | all extracts | variance threshold; default 1.00, or 0.05 for `ap-receipts` |
| `--as-of DATE` | `ar-aging`, `ar-rollforward` | reproduce the period as it stood on that date |
| `--csv PATH` | `ar-aging` | write the per-invoice listing |
| `--top N` | `ar-aging` | customers shown in the report (default 15) |
| `--xlsx PATH` | `cash-flow` | write the workbook |
| `--compare-actuals` | `cash-flow` | show the QBO/Aspire position beside the manual figures |

`doctor` is the end-to-end check: it refreshes a token, resolves the
`Over/Under Aspire` account in QBO, and probes Aspire. It needs a stored refresh
token, so run `authorize` first.

Periods are `YYYY-MM`; dates are `YYYY-MM-DD`.

### Scheduling

Exit codes make these safe to run unattended — see below. A monthly close might be:

```bash
python -m dkc_finance_mart.cli ar-rollforward "$(date -v-1m +%Y-%m)" || true
python -m dkc_finance_mart.cli ap-receipts    "$(date -v-1m +%Y-%m)" || true
```

Re-run each month rather than signing off once: closed periods keep moving. May
2026's A/R was changed on 07-03, 07-22 and 08-07 by back-dated journal entries.

### Exit codes

| Code | Meaning |
|---|---|
| 0 | Tied, or informational (current-mode aging) |
| 2 | A real variance — investigate |
| 3 | Not evaluable — the period's export has not posted, retry later |

Code 3 matters: without it, running a reconciliation before Aspire's month-end
export lands reports a variance the size of a month's revenue. July 2026 showed
732,538.79, which was a missing journal entry rather than a break. A scheduler
should retry on 3, not alert.

## The five extracts

### `ar-aging` — invoice-level A/R, and the control tie

Produces what QuickBooks cannot: every open Aspire invoice, aged, grouped by
customer, with a per-invoice CSV listing. QBO holds this as one balance on one
dummy customer.

**Does it compare Aspire against QuickBooks?** In one of its two modes.

- **Current** (default) — Aspire only, from `Invoice.AmountRemaining`. No
  comparison is attempted, and it says so. Mid-month the Aspire control account
  carries a *credit* balance (-396,133.80 on 2026-08-13 against 667,230.19 of
  open invoices) because payments post daily and charges monthly. Right mode for
  a collections worklist.
- **`--as-of <month-end>`** — reconstructs each open balance from invoice amount
  less allocations applied by that date, then compares the subledger total to
  QBO's `CustomerBalance` for the Aspire customer. This is the control tie.

It is a **control-total** comparison, one number against one number. There is no
transaction-level comparison to make: QBO has no invoice detail. Substantiation
comes from the listing footing to the balance, which is the standard
subledger-to-GL pattern.

`tied` is three-valued — `True`, `False`, or `None` for "not attempted" — so a
skipped comparison never reads as a pass.

The CSV `bucket` column is prefixed (`B1-30`, `B31-60`) because spreadsheets
coerce `1-30` into 30 January on import, silently and unrecoverably. Internal
values and the JSON payload keep the plain labels.

### `ar-rollforward` — A/R movement

```
beginning A/R (QBO, prior period end)
  + invoiced         (Aspire, tax-inclusive)
  - payments/credits (Aspire, by allocation)
= ending A/R         (QBO, period end)
```

Reproduces the hand-prepared January 2026 close exactly, including its
1,345.00 variance, given `--as-of 2026-07-18`.

### `ap-receipts` — transaction-level A/P

The one axis where genuine one-to-one matching works. Aspire pushes each approved
receipt to QBO as its own `Bill`, tagged `PrivateNote: "Aspire Receipt Number: N"`.
May 2026: 90 of 94 matched, 1,174.52 of exposure across 6 exceptions.

### `over-under` — earned versus invoiced

Ties Aspire `RevenueVariances` to the `Over/Under Aspire` plug account.
**Never run against production** — the sign convention below is unverified.

### `cash-flow` — weekly liquidity forecast

Reproduces `/Main/Finance_Accounting/Cash_Flow/CashFlow_Weekly_*.xlsx`: an 8-week
rolling treasury forecast, not a historical cash flow statement. Verified
line-for-line identical to the 2026-08-11 snapshot, all eight weeks.

The arithmetic it owns:

```
Total                   = sum of the week's bills
Assumed received Checks = pct_ar x ar_monthly     <- monthly A/R, not total A/R
Cash Surplus (Shortage) = prior surplus + checks + monthly - bills
```

**The inputs are not derived from QuickBooks and Aspire, and cannot be.** Against
the QBO balance sheet at 2026-08-11: Penn Community is 75,965 lower in the file
(deliberately net of checks in transit and payroll, as its own header note says),
credit cards are live statement balances rather than posted entries, and
`Credit Card - Chase Ink` (30,000) has no account in the chart of accounts at all.
The forecast layer on top — the collection schedule, assumed monthly receipts, and
which bills fall in which week — is judgment, not a query result.

So the snapshot is an INPUT (`config/cashflow/<date>.yml`) and this module owns
the arithmetic and the layout. `--compare-actuals` prints the GL position beside
the manual figures so the adjustment is visible rather than invisible. That
removes the transcription and arithmetic work, which is where errors actually
live, and leaves the judgment where it belongs.

`verify()` checks every computed figure against the source file's own numbers and
exits 2 on any disagreement. It earned its place immediately: it caught two
"Future Payments" rows swept into week 8's bills, overstating them by exactly
37,000.

To build next week's snapshot, copy the newest params file, shift the dates, and
update the bills and collection assumptions.

## Two calibrations the code cannot make for you

**1. The Aspire adjustment sign** (`over-under`). QBO reports liability balances
positive-when-credit; Aspire's `RevenueVariance.Adjustment` convention is not
documented in the Swagger. It is applied through `aspire_adjustment_sign` in
`config/accounts.yml`, both raw figures are always printed, and the extract
detects an equal-and-opposite pair and tells you to flip it.

**2. The as-of date.** Closed periods keep moving. Only **1 of January's 38**
credit memos was allocated inside January; the rest were applied over the
following seven months, one on 2026-08-11. January reads 1,345.00 as of
2026-07-18 and 5,833.03 today. Both are correct. A reconciliation that cannot
state its as-of date cannot be reproduced or audited.

## Layout

```
config/accounts.yml              QB accounts, realm, customer, sign convention
src/dkc_finance_mart/
  config.py                      settings + credential loading
  secretstore.py                 refresh token storage (file | aws)
  qbo/tokens.py                  OAuth2, rotation write-back
  qbo/authorize.py               one-time browser flow (listener or --manual)
  qbo/client.py                  paged /query, /reports, /cdc
  qbo/reports.py                 report JSON flattening (pure, tested)
  aspire/client.py               /Authorization + OData $skip/$top paging
  extracts/ar_aging.py           invoice-level A/R + control tie
  extracts/ar_rollforward.py     A/R movement
  extracts/ap_receipts.py        receipt-to-bill matching
  extracts/over_under.py         earned vs invoiced
  extracts/cash_flow.py          weekly forecast, CashFlow_Weekly format
  extracts/export_status.py      has the month-end export landed?
config/cashflow/2026-08-11.yml   cash-flow snapshot inputs
tests/                           158 tests, no network or credentials
```

## Design notes

**Token rotation is the thing that kills scheduled pipelines.** Intuit rotates
the refresh token periodically; the access token lasts an hour, the refresh token
100 days. `qbo/tokens.py` writes back any rotated token *before* returning an
access token, and treats a write-back failure as fatal — continuing would leave
the stored copy permanently out of sync with Intuit's. 100 days without a refresh
kills the connection and needs a human with a browser, so refresh on a schedule
even when idle.

**The tie-outs are three-way on purpose.** Subledger versus GL balance is the
reconciliation; a third leg against the GL detail localises a break. If a balance
moved more than the journal entries explain, something other than the Aspire
posting touched the account — a manual reclass, a misapplied payment — which is a
different investigation from a subledger disagreement. Two numbers would only
tell you that something is wrong.

**Check whether the period is closed before comparing.** Aspire's export posts
10-16 days after month end (JE 129976 for 05-31 created 06-10; JE 130955 for
06-30 created 07-16). Before it lands, QBO holds the period's payments with none
of its charge. `export_status.py` finds the export by its only available marker —
an A/R debit line whose `Entity` is the Aspire customer — because it carries no
DocNumber and no memo, and twelve entries shared the date 2026-05-31 with only
one of them Aspire's.

**A missing account or customer raises rather than returning zero.** If someone
renames `Over/Under Aspire` or the Aspire customer, the extract fails loudly
instead of reading a zero balance and quietly tying.

**Pagination is owned by the client.** `QBOClient.query()` rejects statements
containing `STARTPOSITION`/`MAXRESULTS` and paginates itself; QBO silently
truncates at 100 rows otherwise. Aspire's `get_all()` pages `$skip`/`$top` for
the same reason — January's 366 invoices exceed one page.

**Payments are summed from allocations, not face amounts.** A/R is relieved when
a payment is applied, which is what `PaymentAllocations` records. Face amounts
happen to agree for checks and EFTs — applied on receipt — but not credit memos.

## Traps in the data

| Trap | Consequence |
|---|---|
| `InvoiceVoid` is `'N'`/`'Y'`, not a boolean | `'N'` is truthy in Python; a plain test reported all 323 open invoices as voided |
| `ReceiptNumber` is not unique | Revisions share a number; picking the wrong row invented a phantom 921.22 variance |
| Several QBO bills can share one receipt tag | Taking the first produced three phantom variances; now paired by amount, then `DocNumber` == `VendorInvoiceNum` |
| Report data rows may omit `type` | Requiring `type == "Data"` found 2 rows of 52 on `CustomerBalance` |
| QBO payments are not journal entries | Comparing A/R journal movement to balance movement can never tie; compare charges to invoiced |
| Credits aged by due date | Reads as 91+ days overdue on money not owed; held in their own bucket |

## Known exclusions

`Contingent Liabilities` (189,226.74 at 6/30/2026) is an AP sub-account holding
what appears to be a parked Tree-Ex dispute — it equals that vendor's entire 91+
aging bucket exactly, and has no matching Aspire receipts. Listed under
`exclusions` in the config and carved out of any AP tie-out.

QBO A/R also contains legacy non-Aspire customers (67,392.96 at 1/31/2026) and
`Condensed Customer` journal entries dated 1999-2002 that have never cleared. The
roll-forward and aging read the Aspire customer's row, not total A/R.

Untagged QBO bills are manual A/P — 838 of 1,340 in 2026 YTD — and are excluded
from the receipt tie-out by design rather than counted as variances.

## Open items

**The as-of control tie does not yet tie.** 31,835.03 at 2026-05-31 and
79,727.08 at 2026-06-30. Not a lookback artifact — identical at every window from
12 to 60 months. Leading hypothesis is the mechanism proved on January: QBO
relieves A/R on **deposit**, Aspire on **allocation**, so a month-end gap is
whatever was received but not deposited. Adding a `BankDeposits` leg would turn
this from a variance into a labelled timing line.

**Post-close changes are undetected.** May 2026's A/R was modified on 07-03,
07-22 and 08-07 by back-dated manual journal entries against real customers. A
period signed off in June no longer holds. A monthly re-run would catch it; a
one-time sign-off will not.

**`over-under` has never run against production.** Needs a first run to settle
the sign convention.

## Not yet built

Warehouse load; CDC-based incremental sync (`QBOClient.cdc()` exists but nothing
calls it); the `BankDeposits` leg; post-close change detection.
`DKC/dev/aspire_api/aspire_report.py` has a `reconcile YYYY-MM` command covering
the A/R roll-forward interactively — worth retiring in favour of
`ar-rollforward`, which now does it unattended.
