# dkc-finance-mart

Finance data for DKC Landscaping, from QuickBooks Online (QBO) and Aspire. The
repo holds two separate workflows that share one set of source connectors:

| | **Data pipeline** | **Analytics** |
|---|---|---|
| What | Lands every QBO entity (plus daily snapshots of 7 QBO reports) and every Aspire collection in AWS as Apache Iceberg tables | Reconciles QBO against Aspire and produces the finance reports |
| Runs | AWS Glue + Step Functions: QBO entities 05:00 ET, Aspire 05:30 ET, QBO reports 07:00 ET | On demand from the CLI (`python -m dkc_finance_mart.cli …`) |
| Reads | QBO and Aspire APIs (incremental after the first backfill) | Live QBO + Aspire APIs |
| Writes | `qbo_bronze` / `qbo_silver` / `aspire_bronze` / `aspire_silver` Iceberg tables and `qbo_gold` views (Athena, `us-east-2`) | Workbooks, HTML and CSV in `app/out/` |
| Deployed by | GitHub Actions + Terraform | nothing to deploy |
| Start here | [`pipeline/README.md`](pipeline/README.md) | [`app/README.md`](app/README.md) |

```
                 ┌───────────────────────── connectors (shared) ─────────────────────────┐
                 │ config + secrets · QBO client / OAuth / token lease · Aspire client   │
                 └───────────────┬───────────────────────────────────────┬───────────────┘
                                 │                                       │
   pipeline:  QBO ─► Glue extract ─► S3 bronze ─► Glue merge ─► Iceberg silver ─► Athena gold views ─► Excel
              Aspire ─► Glue extract ─► S3 bronze ─► Glue merge ─► Iceberg silver (aspire_silver)
   analytics: QBO + Aspire ─► CLI extracts ─► reconciliation workbooks / HTML / CSV
```

## Repository map

```
README.md                         this file
pyproject.toml, requirements.txt  one Python package: dkc_finance_mart (Python 3.11+)
config/accounts.yml               shared: QBO realm, minor version, account names, sign convention

app/                              the application: one Python package plus the CLI's inputs and outputs
  README.md                         the reconciliation workflow: what each extract does, how to run it
  src/dkc_finance_mart/             the package (built into the wheel the Glue jobs install)
    cli.py                          command line for authorize/doctor and every analytics extract
    connectors/                     shared by pipeline and analytics
      config.py, secretstore.py       settings (REPO_ROOT, APP_ROOT); refresh-token storage (file | aws)
      qbo/                            client (paged /query, /reports, /cdc), OAuth tokens,
                                      authorize flow, report flattening, shared-token lease
      aspire/                         Aspire API client (OData, keyset paging, retries)
    pipeline/                       ingestion code the Glue jobs run
      runtime.py, sql.py, stores.py,  shared: Glue/Spark plumbing, Iceberg SQL builders,
      values.py                         S3 sink + DynamoDB state, value converters
      qbo/                            QBO -> bronze -> silver: registry, run modes, extract, flatten,
                                      report snapshots, gold view rendering, quality checks
      aspire/                         Aspire -> bronze -> silver: registry, extract, flatten
    analytics/                      reconciliation extracts, report writers, gold-workbook export
  cashflow/                         cash-flow forecast snapshots (YAML)
  out/                              generated reports (git-ignored)

pipeline/                         everything deploy-time for the data pipelines
  README.md                         deployment and operations guide (both pipelines)
  infra/terraform/                  shared: bootstrap, shared (secrets, lease, artifacts), envs/{dev,prod}
  qbo/                              QuickBooks Online pipeline
    config/qbo_entities.yml           which QBO entities to ingest, and how
    config/qbo_reports.yml            which QBO reports to snapshot daily, and with which dates
    glue/jobs/                        qbo_extract, qbo_merge, qbo_quality, qbo_reports
    gold/views/                       qbo_gold Athena views (GL detail, monthly TB, aging, cash, ...)
    terraform/                        the qbo_pipeline module (lake bucket, Athena workgroup, jobs, SFN)
  aspire/                           Aspire pipeline
    README.md                         what it loads, how a run decides, how to operate it
    config/aspire_entities.yml        which Aspire collections to ingest, and how
    glue/jobs/                        aspire_extract, aspire_merge, aspire_quality
    gold/views/                       Aspire-vs-QBO tie-out views (land in qbo_gold)
    terraform/                        the aspire module (databases, jobs, SFN, schedules)

docs/design/                      design docs (HTML): QBO and Aspire ingestion, + the QBO entity probe

tests/
  pipeline/qbo/                   registry, run modes, extract, flatten, report snapshots, gold, lease, SQL
  pipeline/aspire/                registry, extract, flatten, client paging and retries
  analytics/                      the extracts
.github/workflows/                ci.yml (PRs), deploy.yml (main -> dev -> prod)
```

Dependencies point one way: `pipeline` and `analytics` both import from
`connectors`. The one crossing is `analytics.gold_workbook`, which reuses
`pipeline.qbo.gold` to query the gold views; the pipeline never imports analytics.

## Setup

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt        # or: pip install -e ".[dev]"
export PYTHONPATH=app/src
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

### QBO authorization (one time, needs a browser)

OAuth2 has no headless first step. A human authorizes once to mint a refresh
token; everything after that runs unattended until the 100-day clock expires.

#### Prerequisites at developer.intuit.com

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

#### Run it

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

#### When it fails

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

### Where the QBO refresh token lives

`SECRET_BACKEND` selects the store, and both workflows use the same code
(`connectors/qbo/tokens.py`):

| `SECRET_BACKEND` | Store | When |
|---|---|---|
| `file` (default) | `~/.dkc/qbo__dkc__refresh_token`, mode 0600 | before the AWS cutover |
| `aws` | Secrets Manager `qbo/dkc/refresh_token` (`us-east-2`) | after step 3 of `pipeline/README.md`; required once the pipeline runs |

There is **one** production refresh token, and Intuit rotates it. Once it moves
to AWS, the laptop CLI, dev and prod all share it. Set `QBO_API_LEASE_TABLE=qbo-api-lease` so
the CLI takes the same lease as the Glue jobs before refreshing; a CLI run
during a pipeline run waits instead of racing it. A copy left in `~/.dkc` after
the cutover goes stale and must be deleted.

AWS access for DKC's account (`429870640818`) is the `dkc` CLI profile:
`aws login --profile dkc`. Your `default` profile is a different account, and
every Terraform stack refuses to run against it.

## Connector design notes

**Token rotation is the thing that kills scheduled pipelines.** Intuit rotates
the refresh token periodically; the access token lasts an hour, the refresh token
100 days. `qbo/tokens.py` writes back any rotated token *before* returning an
access token, and treats a write-back failure as fatal — continuing would leave
the stored copy permanently out of sync with Intuit's. 100 days without a refresh
kills the connection and needs a human with a browser, so refresh on a schedule
even when idle.


**Pagination is owned by the client.** `QBOClient.query()` rejects statements
containing `STARTPOSITION`/`MAXRESULTS` and paginates itself; QBO silently
truncates at 100 rows otherwise. Aspire's `get_all()` pages `$skip`/`$top` for
the same reason — the January reconciliation's 366 invoices exceed one page.

**QBO name lists hide inactive rows.** `SELECT * FROM Account` returns active
accounts only. Queries that need everything (the pipeline, any tie-out by
account) add `Active IN (true, false)`. On 2026-12-15, 98 of 753 accounts and
38 of 70 classes were inactive.

**`COUNT(*)` is not always the row count.** ExchangeRate reports 100 but
returns about a million daily rates, which is why the pipeline skips it (DKC is
single-currency). Large scans page by `WHERE Id > …` rather than by offset,
which also avoids QBO's pagination-offset limit (error LIST-10418).

## Tests

```bash
pytest -q                      # everything, no network or credentials
pytest -q tests/pipeline       # one workflow
ruff check app/src/dkc_finance_mart/pipeline app/src/dkc_finance_mart/connectors/aspire pipeline/qbo/glue pipeline/aspire/glue tests/pipeline
```

CI runs the suite on Python 3.11, the Glue 5 runtime, plus `terraform validate`
on every stack. See `.github/workflows/ci.yml`.
