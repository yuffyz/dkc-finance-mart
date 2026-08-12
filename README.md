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

## Usage

```bash
python -m dkc_finance_mart.cli doctor           # credentials + connectivity
python -m dkc_finance_mart.cli over-under 2026-01
python -m dkc_finance_mart.cli over-under 2026-01 --json --tolerance 5
```

`doctor` is the end-to-end check: it refreshes a token, resolves the
`Over/Under Aspire` account in QBO, and probes Aspire. It needs a stored refresh
token, so run `authorize` first.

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
