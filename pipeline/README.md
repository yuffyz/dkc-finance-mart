# Data pipelines: QBO and Aspire → AWS Iceberg

How to stand up and operate the ingestion pipelines in DKC's AWS account. Most of
this guide is the QuickBooks Online pipeline; the Aspire pipeline reuses the same
shared stacks, lake bucket and deploy workflow and is described in
[`aspire/README.md`](aspire/README.md). The design docs are in [`docs/design/`](../docs/design/):
[QBO](../docs/design/qbo-ingestion-glue-iceberg.html) and
[Aspire](../docs/design/aspire-ingestion-glue-iceberg.html).
Shared setup (Python environment, QBO credentials, authorization) is in the
[main README](../README.md#setup).

| Path | What |
|---|---|
| `pipeline/infra/terraform/` | shared stacks: `bootstrap/`, `shared/`, `envs/dev`, `envs/prod` (each env wires both pipelines) |
| `pipeline/qbo/config/qbo_entities.yml` | QBO entity registry: mode, lines, partition, CDC, dropped fields, inactive rows |
| `pipeline/qbo/glue/jobs/` | Glue entrypoints `qbo_extract.py`, `qbo_merge.py`, `qbo_quality.py`, `qbo_reports.py` |
| `pipeline/qbo/terraform/` | the QBO module: lake bucket, Athena workgroup, databases, jobs, state machines |
| `docs/design/` | design docs (QBO, Aspire) + the 2026-12-01 QBO entity probe |
| `pipeline/aspire/` | the Aspire pipeline: registry, Glue jobs, Terraform module ([README](aspire/README.md)) |
| `app/src/dkc_finance_mart/pipeline/` | shared Python (`runtime`, `sql`, `stores`, `values`) plus `qbo/` and `aspire/` |
| `app/src/dkc_finance_mart/connectors/qbo/lease.py` | the shared-token lease (also used by the laptop CLI) |
| `tests/pipeline/{qbo,aspire}/` | tests, no network |

| | |
|---|---|
| AWS account | `429870640818` (CLI profile `dkc`, sign in with `aws login --profile dkc`) |
| Region | **`us-east-2`**. The account blocks `us-east-1`. |
| QBO realm | `123146065192254` (production; dev uses the same token) |
| GitHub repo | `yuffyz/dkc-finance-mart` |

## What gets deployed

```
EventBridge Scheduler ──► Step Functions qbo-ingest-<env>
  daily 05:00 ET            1. qbo-extract-<env>   QBO API → s3://dkc-lake-<env>-…/bronze/qbo/…  (holds the API lease)
  Sun 06:00 ET (+sweep)     2. qbo-merge-<env>     one Glue run per changed entity → Iceberg silver
                            3. qbo-quality-<env>   count tie + JE balance (weekly: Iceberg maintenance)
                            4. commit              DynamoDB qbo-ingest-state-<env>: watermark, status
                            ✗  any failure         SNS qbo-ingest-alerts-<env>, nothing committed

EventBridge Scheduler ──► Step Functions qbo-reports-<env>
  daily 07:00 ET            qbo-reports-<env>      7 QBO reports as of yesterday → bronze JSON +
                                                   qbo_silver.rpt_* (holds the API lease while calling QBO)
                            ✗  any failure         SNS, no report rows written for that date
```

See [Report snapshots](#report-snapshots) for what the report tables contain.

Four Terraform stacks under `pipeline/infra/terraform/`:

| Stack | Applied by | State key | Owns |
|---|---|---|---|
| `bootstrap/` | an admin, once | `qbo/bootstrap.tfstate` | state bucket `dkc-tfstate-429870640818`, GitHub OIDC provider, roles `gha-qbo-plan`, `gha-qbo-deploy-dev`, `gha-qbo-deploy-prod` |
| `shared/` | an admin, rarely | `qbo/shared.tfstate` | secrets `qbo/dkc/refresh_token` + `qbo/dkc/client` + `aspire/dkc/client`, lease table `qbo-api-lease`, bucket `dkc-artifacts-429870640818` |
| `envs/dev` | GitHub Actions | `qbo/dev.tfstate` | `qbo/terraform` + `aspire/terraform` with `dev_` databases, **schedules off** |
| `envs/prod` | GitHub Actions, manual run only | `qbo/prod.tfstate` | `qbo/terraform` + `aspire/terraform`, schedules on |

Every stack pins `allowed_account_ids = ["429870640818"]`. If a command runs
under the wrong profile (your `default` profile is a *different* account),
Terraform refuses instead of creating resources there.

## How a run decides what to load

Schedules always send `{"mode": "auto"}`. For each entity the extract job reads
its row in `qbo-ingest-state-<env>`:

| State | The run does |
|---|---|
| no row, or `status = pending` | **backfill**: all history, `ORDERBY Id`, replaces the silver table |
| `status = incremental` | **incremental**: `LastUpdatedTime >= watermark`, MERGE, plus CDC deletes |
| input `{"mode": "full", "entities": [...]}` | backfill again for just those entities |
| registry `mode: full` (TaxCode, Preferences, …) | full reload every run |

The commit step writes `status = incremental` and the new watermark **only
after quality passes**. A failed first batch leaves the entity pending, and the
next run backfills it again. You never switch anything by hand after the first
load.

---

## Prerequisites

- Terraform ≥ 1.10 (CI uses 1.15.8), AWS CLI ≥ 2.32, `gh`, `jq`, Python 3.11+.
- Admin access to DKC's AWS account: `aws login --profile dkc`, then
  `export AWS_PROFILE=dkc`. Check with `aws sts get-caller-identity`; the
  account must be `429870640818`.
- Admin rights on the GitHub repo (variables and environments).
- Your laptop's working QBO setup (Keychain client keys + a refresh token in
  `~/.dkc`). `python -m dkc_finance_mart.cli doctor` should pass before you start.

All commands run from the repo root unless they `cd`.

## Step 1: bootstrap (once)

```bash
export AWS_PROFILE=dkc
cd pipeline/infra/terraform/bootstrap
terraform init
terraform plan            # expect: 16 to add
terraform apply
```

Then move this stack's state into the bucket it just created:

```bash
# uncomment the backend block in backend.tf, then:
terraform init -migrate-state      # answer "yes"
rm -f terraform.tfstate terraform.tfstate.backup
cd ../../../..
```

## Step 2: shared stack

```bash
cd pipeline/infra/terraform/shared
terraform init
terraform apply           # 2 secrets (no values), lease table, artifacts bucket
cd ../../../..
```

## Step 3: secrets and the token cutover

The Intuit app keys. This reads the Keychain-backed variables from your shell,
so nothing is typed or echoed:

```bash
jq -n --arg id "$QBO_CLIENT_ID" --arg secret "$QBO_CLIENT_SECRET" \
  '{client_id: $id, client_secret: $secret}' > /tmp/qbo-client.json
chmod 600 /tmp/qbo-client.json
aws secretsmanager put-secret-value --secret-id qbo/dkc/client \
  --secret-string file:///tmp/qbo-client.json
rm /tmp/qbo-client.json
```

**The refresh token.** Do these three steps together, without running the CLI
in between. From the moment the token is in AWS, the laptop's copy goes stale
the first time either side refreshes.

```bash
# 1. move the token into Secrets Manager
aws secretsmanager put-secret-value --secret-id qbo/dkc/refresh_token \
  --secret-string "file://$HOME/.dkc/qbo__dkc__refresh_token"

# 2. point the laptop CLI at it, permanently: add to ~/.zshrc, then `exec zsh`
export AWS_PROFILE=dkc
export AWS_REGION=us-east-2
export SECRET_BACKEND=aws
export QBO_API_LEASE_TABLE=qbo-api-lease

# 3. prove it works (refreshes through Secrets Manager under the lease)
PYTHONPATH=app/src python -m dkc_finance_mart.cli doctor
```

Once `doctor` passes, delete the old copy so nothing can use it:

```bash
rm ~/.dkc/qbo__dkc__refresh_token
```

The laptop venv needs `pip install -e ".[aws]"` (boto3 plus `botocore[crt]`;
without crt, boto3 cannot use `aws login` credentials and `doctor` reports
"Missing Dependency").

From now on the laptop CLI needs a live AWS sign-in. If `doctor` fails with an
AWS credentials error, run `aws login --profile dkc`; the QBO token itself is
fine.

## Step 4: GitHub configuration

```bash
gh variable set AWS_ACCOUNT_ID --body 429870640818
gh variable set ALERT_EMAILS --body '["you@dkc.us"]'     # failure alert recipients (JSON list)

# environments: both deploy from main only
gh api -X PUT repos/yuffyz/dkc-finance-mart/environments/dev \
  --input - <<'EOF'
{"deployment_branch_policy": {"protected_branches": false, "custom_branch_policies": true}}
EOF
gh api -X POST repos/yuffyz/dkc-finance-mart/environments/dev/deployment-branch-policies -f name=main

gh api -X PUT repos/yuffyz/dkc-finance-mart/environments/prod \
  --input - <<EOF
{"deployment_branch_policy": {"protected_branches": false, "custom_branch_policies": true}}
EOF
gh api -X POST repos/yuffyz/dkc-finance-mart/environments/prod/deployment-branch-policies -f name=main
```

The deploy roles trust only the `<env>` environment of this repo: subject
`repo:yuffyz/dkc-finance-mart:environment:<env>`, or the immutable form GitHub
actually issues here, `repo:yuffyz@27201329/dkc-finance-mart@1331307358:environment:<env>`
(check with `gh api repos/yuffyz/dkc-finance-mart/actions/oidc/customization/sub`),
so the branch policy above is what limits deploys to `main`. (Branch policies
on a private repo need GitHub Pro or higher.)

There is no approval prompt for prod: required reviewers on a private repo need
GitHub Enterprise. Instead `deploy.yml` never deploys prod on a push; prod only
deploys when someone with write access starts the workflow by hand (Step 5).

Each SNS email subscriber gets a confirmation email after the first deploy and
must click the link, or alerts are silently dropped.

## Step 5: first deploy

Open a PR with this code. `ci.yml` runs lint, tests on Python 3.11, a wheel
build, `terraform validate` on every stack, and a `terraform plan` for dev
(shown in the job summary). Merge to `main` and `deploy.yml` will:

1. build the wheel and upload it, with the Glue scripts and config, to
   `s3://dkc-artifacts-429870640818/qbo/<sha>/`
2. `terraform apply` **dev**
3. run a smoke execution in dev: `{"mode":"auto","entities":["Account","Class"]}`.
   On a fresh environment that's a backfill; later runs are incremental.

and stop there. To deploy **prod**: Actions → deploy → Run workflow, branch
`main`, target `prod` (or `gh workflow run deploy.yml -f target=prod`). That
re-runs build, dev and the smoke test for that commit, then `terraform apply`
**prod**. A rollback is the same manual run on an older commit.

## Step 6: first production backfill

Start it by hand instead of waiting for 05:00:

```bash
SFN=$(terraform -chdir=pipeline/infra/terraform/envs/prod output -raw state_machine_arn)
aws stepfunctions start-execution --state-machine-arn "$SFN" \
  --name "backfill-$(date +%Y%m%d-%H%M)" --input '{"mode":"auto"}'
```

It loads all 29 enabled entities (~290k records). Expect 15–20 minutes of
extract; a live test on 2026-12-16 took 639s for Account, JournalEntry and
Attachable alone, most of it Attachable's 108k rows. Then one merge per
entity runs, four at a time. Watch it in the Step Functions
console. When it succeeds:

```bash
# every entity should now read status=incremental
aws dynamodb scan --table-name qbo-ingest-state-prod \
  --projection-expression "entity, #s, watermark, last_row_count" \
  --expression-attribute-names '{"#s":"status"}' --output table

# the quality report for the run
aws s3 cp "s3://dkc-lake-prod-429870640818/bronze/qbo/_quality/<execution-name>.json" - | jq .
```

Query the result in Athena: workgroup `dkc-finance-prod`, database `qbo_silver`.

```sql
SELECT count(*) FROM qbo_silver.bill WHERE NOT is_deleted;
SELECT * FROM qbo_silver.journal_entry_line WHERE txn_date >= DATE '2026-11-01' LIMIT 50;
```

The next scheduled run at 05:00 ET is incremental for every entity.

---

## Operating it

### Manual runs

| Purpose | Input |
|---|---|
| Normal (what the schedule sends) | `{"mode":"auto"}` |
| Reload one or more entities from scratch | `{"mode":"full","entities":["Bill","BillPayment"]}` |
| Find deletes CDC can't see | `{"mode":"auto","id_sweep":true}` |
| Dev smoke | `{"mode":"auto","entities":["Account","Class"]}` |

```bash
aws stepfunctions start-execution --state-machine-arn "$SFN" --input '<json>'
```

Dev has no schedule. Start dev runs by hand, and keep them small: dev uses the
production token and waits for prod on the lease.

### Gold views

`qbo_gold` holds Athena views over silver, defined in `pipeline/qbo/gold/views/*.sql`
and applied by the deploy workflow after `terraform apply` (dev skips views whose
source tables it does not have). Views always show the latest merged data;
there is nothing to refresh.

| View | Grain |
|---|---|
| `gl_detail` | one GL posting: both sides of every transaction, rebuilt from silver (AP/AR/bank/sales tax sides included), `debit` / `credit` / `net_amount`, period, account, class, location, entity |
| `gl_detail_recent` | `gl_detail` for the current and prior year (sized for a sheet) |
| `trial_balance_monthly` | account × month: activity and closing `balance` exactly as QBO's TrialBalance shows it (P&L accounts reset each year; prior-year income closed into Retained Earnings) |
| `tb_tie_check` | accounts where the rebuilt balance differs from the latest `rpt_trial_balance` snapshot; **empty = ties to the cent** |
| `ar_open_items`, `ap_open_items` | open items with aging bucket, from the latest QBO aging-detail snapshot |
| `cash_activity` | bank postings with running balance; operating accounts and internal transfers flagged (`config/accounts.yml`) |
| `over_under_monthly` | the Over/Under Aspire plug by month: JE movement, other movement (should be zero), closing balance |
| `invoices`, `bills`, `payments`, `deposits`, `customers`, `vendors`, `accounts` | flat lists; customer/vendor contact details left out |

The Aspire-vs-QBO tie-outs live in the same database, defined in
`pipeline/aspire/gold/views/*.sql` (numbered 70+, applied after the QBO views
they read). Each has a `status` column; see
[`aspire/README.md`](aspire/README.md#tie-outs-against-qbo) for what each status means.

| View | Grain |
|---|---|
| `tieout_summary_monthly` | tie-out × month: Aspire amount, QBO amount, difference, status, break count |
| `tieout_over_under_monthly` | month: Aspire invoiced − earned revenue vs the Over/Under Aspire journal |
| `tieout_ar_rollforward_monthly` | month: Aspire invoiced − applied vs the Aspire customer's A/R movement, by leg |
| `tieout_receipt_bill` | Aspire receipt number vs the QBO bill(s) tagged with it |
| `tieout_deposit` | Aspire bank deposit vs QBO deposit lines; plus QBO-only deposit amounts |
| `close_checklist_monthly` | EOM checklist task × month: the "should be zero" checks (tasks 3, 31, 32, 41, 42, 45) and open-item counts |
| `close_inventory_holding_monthly` | month: approved receipts vs bills into Inventory Holding, and holding cleared by the export JE |
| `close_exceptions` | one Aspire record that needs a look before close (tickets not invoiced, open past start, completed after contract end, invoices outside contract, payments not deposited, …) |

`gl_detail` assumes a few accounts QBO posts to implicitly (AR 90, AP 92,
Undeposited Funds 30, Sales Tax Payable 199, Uncategorized Income 205 for one
amount-only 2020 invoice line); they are listed at the top of
`10_gl_detail.sql`. The daily report job runs `tb_tie_check` after each
TrialBalance snapshot and fails (SNS) on any mismatch; at the first run on
2026-12-16 all 417,965 postings balanced and every account matched.

By hand:

```bash
python -m dkc_finance_mart.pipeline.qbo.gold --env prod            # (re)apply every view
python -m dkc_finance_mart.pipeline.qbo.gold --env prod --check    # TB tie; exit 1 on a mismatch
python -m dkc_finance_mart.pipeline.qbo.gold --env prod --print    # rendered SQL only
python -m dkc_finance_mart.cli gold-workbook                   # every view -> one .xlsx (app/out/)
```

Adding a view: drop a `NN_name.sql` file with one `CREATE OR REPLACE VIEW
${gold}.name AS ...` (placeholders: `${silver}`, `${gold}`, and account names
from `config/accounts.yml`; write a literal `$` as `$$`). Files apply in name
order, so a view that reads another sorts after it.

### Report snapshots

The `qbo-reports-<env>` state machine runs daily at 07:00 ET (prod only) and
asks QBO for each report in `pipeline/qbo/config/qbo_reports.yml` **as of
yesterday** (New York time):

| Table (`qbo_silver.`) | Report | Variants (`variant` column) |
|---|---|---|
| `rpt_trial_balance` | TrialBalance | `ytd`: fiscal year start → as of |
| `rpt_balance_sheet` | BalanceSheet | `as_of` |
| `rpt_profit_and_loss` | ProfitAndLoss | `mtd`, `ytd` |
| `rpt_aged_receivable_detail` | AgedReceivableDetail | `as_of` |
| `rpt_aged_payable_detail` | AgedPayableDetail | `as_of` |
| `rpt_customer_balance` | CustomerBalance | `as_of` |
| `rpt_general_ledger` | GeneralLedger | `mtd`, `prior_month` (late postings to last month keep showing up) |

Every row carries `snapshot_date` (the as-of date), `variant`, `start_date` /
`end_date`, its place in the report (`row_type` Data / Summary / Header,
`depth`, `section_path` like `ASSETS > Current Assets > Bank Accounts`,
`row_seq` for QBO's display order), the first cell as `label` / `label_id`, then
one typed column per report column (money as `decimal(18,2)`, dates as `date`)
and `<column>_id` wherever QBO attached an id (account, customer, transaction).

- **Filter `row_type <> 'Summary'`** when summing; Summary rows are QBO's own
  section totals. `Header` rows are parent accounts that hold a balance of their
  own (Accounts Receivable, Fixed Assets subgroups) and must be included.
- A rerun for the same date **replaces** that date's rows; other dates are untouched.
- Before writing, the job checks that the trial balance balances, assets equal
  liabilities + equity, and the rows add up to each report's TOTAL. If any check
  fails, nothing is written for any report and SNS alerts.
- Raw JSON: `s3://dkc-lake-<env>-…/bronze/qbo/_reports/<Report>/snapshot_date=<d>/<variant>.json.gz`.

Manual runs (`--state-machine-arn` from `terraform output -raw reports_state_machine_arn`):

| Purpose | Input |
|---|---|
| Normal (what the schedule sends) | `{"as_of":"yesterday"}` |
| A past date, e.g. a month-end | `{"as_of":"2026-11-30"}` |
| Only some reports | `{"as_of":"2026-11-30","reports":["BalanceSheet","TrialBalance"]}` |

QBO computes reports as of any date, so past month-ends can be filled in this
way. A past date reflects the books *today*, not what they showed back then.

### Adding an entity

Set `enabled: true` (or add a new entry) in `pipeline/qbo/config/qbo_entities.yml`, make
sure `app/src/dkc_finance_mart/pipeline/qbo/flatten.py` has a `HEADERS` entry for it
(the registry test fails otherwise), and deploy. The next run backfills that
entity alone while the others stay incremental.

### Changing a table's columns

Add the column to its spec in `flatten.py`. The merge job runs
`ALTER TABLE … ADD COLUMNS` on its next run. Existing rows get the value only
after a reload: `{"mode":"full","entities":["<Entity>"]}`. Every row also keeps
the source record in `_raw`, so you can backfill a new column with SQL instead.

### Rollback

Every build lives at `qbo/<sha>/` for 180 days. Re-run the `deploy` workflow
(Actions → deploy → Run workflow) on the older commit, or apply locally:

```bash
terraform -chdir=pipeline/infra/terraform/envs/prod apply -var artifact_sha=<older-sha>
```

### When QBO authorization dies

Symptom: alert with `ReauthorizationRequired`, or Intuit returns
`invalid_grant`. The refresh token lapsed (100 days unused) or was superseded.
A human with a browser re-authorizes, and the new token goes straight to
Secrets Manager because the laptop runs with `SECRET_BACKEND=aws`:

```bash
PYTHONPATH=app/src python -m dkc_finance_mart.cli authorize --manual \
  --redirect-uri https://quantumdev.us/qbo/callback
PYTHONPATH=app/src python -m dkc_finance_mart.cli doctor
```

Then re-run the failed execution with `{"mode":"auto"}`. Nothing was committed
by the failed run, so it resumes from the last good watermarks.

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| Extract runs long, logs `QBO API lease held by …; waiting` | Another holder (prod run, dev run, or the laptop CLI) has the token. It waits up to 30 min, then fails with `LeaseBusy`. If a holder died, its lease expires after 30 min. |
| Quality: `silver has N live rows, QBO COUNT(*) was M` | Rows changed in QBO between extract and count (rare at 05:00), or deletes on an entity without CDC that the weekly sweep hasn't caught yet. Re-run; if it persists, `{"mode":"full","entities":["X"]}`. |
| Quality: `unbalanced entries` | A journal entry's lines don't balance in silver, which points to a flatten bug, since QBO enforces balance. Check `_raw` for the listed `txn_id`. |
| `AccessDenied` on Glue/DynamoDB/Step Functions | Wrong region. Use `us-east-2`; `us-east-1` is blocked in this account. |
| `Error: AWS account ID not allowed` | You're on the `default` profile (another account). `export AWS_PROFILE=dkc`. |
| Glue fails installing the wheel | The wheel name in `--additional-python-modules` must match the file in `qbo/<sha>/dist/`. CI passes it as `wheel_name`; for local applies keep the default or pass it. |
| No alert emails | The SNS subscription was never confirmed. Check the topic's subscriptions in the console. |
| Extract logs `retrying with page size …` | A backfill page kept timing out (big Aspire summary journal entries); it retries from the same Id with a smaller page. No action needed unless it fails at 50 rows. |
| `ExpiredToken` from the laptop CLI | AWS sign-in expired. `aws login --profile dkc`. |

## Not built yet

These are in the design but not in this deployment:

- **Live Excel connection and shared access** (rest of design phase 4): an
  Athena ODBC DSN for Excel, the FinanceAnalyst permission set and Lake
  Formation grants limiting analysts to `qbo_gold`. Until then the gold views
  reach Excel through `gold-workbook` (see [Gold views](#gold-views)), run by
  someone with access to the AWS account.
- **Glue table optimizers.** Their Terraform resource needs the tables to
  exist at plan time, and the jobs create them. The weekly run does
  compaction, snapshot expiry and orphan cleanup instead (`qbo_quality.py
  --maintenance true`).
- **Token-age alarm.** Instead, the "no successful run in 26 h" alarm
  catches a dead token within a day.
