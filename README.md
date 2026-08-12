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

This repo currently implements the middle one, which is the axis nothing else
covers and which has to be right before the other two mean anything.

## Setup

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
export PYTHONPATH=src
```

Credentials come from the environment. Keychain-backed exports in `~/.zshrc`
keep them off disk in plaintext:

```bash
export QBO_CLIENT_ID="$(security find-generic-password -a "$USER" -s qbo_client_id -w 2>/dev/null)"
export QBO_CLIENT_SECRET="$(security find-generic-password -a "$USER" -s qbo_client_secret -w 2>/dev/null)"
export ASPIRE_CLIENT_ID="$(security find-generic-password -a "$USER" -s aspire_client_id -w 2>/dev/null)"
export ASPIRE_SECRET="$(security find-generic-password -a "$USER" -s aspire_secret -w 2>/dev/null)"
```

**QBO keys must be the Production pair.** Realm `123146065192254` is a real
company; Development/sandbox keys cannot authorize it.

## Usage

```bash
python -m dkc_finance_mart.cli authorize        # once, from a laptop, opens a browser
python -m dkc_finance_mart.cli doctor           # credentials + connectivity
python -m dkc_finance_mart.cli over-under 2026-01
python -m dkc_finance_mart.cli over-under 2026-01 --json --tolerance 5
```

`over-under` exits **0** on a tie, **2** on a variance, so a scheduler can gate
on it.

### Verify the sign convention on the first run

QBO reports liability balances positive-when-credit. Aspire's
`RevenueVariance.Adjustment` sign convention is **not documented in the Swagger**,
so it is applied through `aspire_adjustment_sign` in `config/accounts.yml` and
both raw figures are always printed.

If the first run reports a variance of roughly twice the expected magnitude and
prints `Sides are equal and opposite`, flip that value to `-1` and note why in
the commit message. This is the one calibration the code cannot do for you.

## Layout

```
config/accounts.yml              QB account names, realm, sign convention
src/dkc_finance_mart/
  config.py                      settings + credential loading
  secretstore.py                 refresh token storage (file | aws)
  qbo/tokens.py                  OAuth2, rotation write-back
  qbo/authorize.py               one-time browser flow
  qbo/client.py                  paged /query, /reports, /cdc
  qbo/reports.py                 report JSON flattening (pure, tested)
  aspire/client.py               /Authorization + OData $skip/$top paging
  extracts/over_under.py         the tie-out
tests/                           22 tests, no network or credentials
```

## Design notes

**Token rotation is the thing that kills scheduled pipelines.** Intuit rotates
the refresh token periodically; the access token lasts an hour, the refresh token
100 days. `qbo/tokens.py` writes back any rotated token *before* returning an
access token, and treats a write-back failure as fatal — continuing would leave
the stored copy permanently out of sync with Intuit's. 100 days without a refresh
kills the connection and needs a human with a browser, so refresh on a schedule
even when idle.

**The tie-out is three-way on purpose.** Aspire adjustment vs QB balance movement
is the reconciliation; QB balance movement vs QB journal-entry lines localises a
break. If the balance moved more than the journal entries explain, something
other than the Aspire posting touched the account — a manual reclass, a
misapplied payment — and that is a different investigation from a subledger
disagreement. Two numbers would only tell you that something is wrong.

**A missing account raises rather than returning zero.** If someone renames
`Over/Under Aspire` in QBO, the extract fails loudly instead of reading a zero
balance and quietly tying.

**Pagination is owned by the client.** `QBOClient.query()` rejects statements
containing `STARTPOSITION`/`MAXRESULTS` and paginates itself; QBO silently
truncates at 100 rows otherwise. Aspire's `get_all()` pages `$skip`/`$top` for
the same reason — the January reconciliation's 366 invoices exceed one page.

## Known exclusions

`Contingent Liabilities` (189,226.74 at 6/30/2026) is an AP sub-account holding
what appears to be a parked Tree-Ex dispute — it equals that vendor's entire 91+
aging bucket exactly, and has no matching Aspire receipts. It is listed under
`exclusions` in the config and must be carved out of any AP tie-out.

## Not yet built

A/R roll-forward and AP/cost axes; warehouse load; CDC-based incremental sync
(`QBOClient.cdc()` exists but nothing calls it). `DKC/dev/aspire_api/aspire_report.py`
already has a `reconcile YYYY-MM` command covering the A/R roll-forward
interactively — worth folding in rather than rewriting.
