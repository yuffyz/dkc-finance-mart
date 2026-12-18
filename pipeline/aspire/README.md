# Aspire pipeline: Aspire Cloud API → AWS Iceberg

Lands every Aspire collection DKC uses (opportunities, work tickets, time,
invoices, payments, receipts, properties, contacts, catalog, reference data) in
`aspire_silver`, queryable from Athena next to `qbo_silver` / `qbo_gold`.

It runs in the same AWS account, region, lake bucket, artifact build and deploy
workflow as the QBO pipeline. Shared setup (stacks, roles, the deploy workflow)
is in the [pipeline README](../README.md); the design and its reasoning are in
[`docs/design/aspire-ingestion-glue-iceberg.html`](../../docs/design/aspire-ingestion-glue-iceberg.html).

| Path | What |
|---|---|
| `config/aspire_entities.yml` | registry: key, mode, change-timestamp field, child tables, dropped fields |
| `glue/jobs/` | `aspire_extract.py`, `aspire_merge.py`, `aspire_quality.py` |
| `terraform/` | the module: databases, state table, Glue role + jobs, state machine, schedules, alarms |
| `app/src/dkc_finance_mart/pipeline/aspire/` | registry, extract (plans, paging, key snapshot), flatten (schema inference) |
| `app/src/dkc_finance_mart/connectors/aspire/client.py` | API client: auth, retries, keyset and offset paging |
| `tests/pipeline/aspire/` | tests, no network |

## What gets deployed (per env)

```
EventBridge Scheduler ──► Step Functions aspire-ingest-<env>
  Mon-Sat 05:30 ET          1. aspire-extract-<env>   Aspire API → s3://dkc-lake-<env>-…/bronze/aspire/…
  Sun 05:30 ET (+maint.)    2. aspire-merge-<env>     all collections in one Spark run → Iceberg
                            3. aspire-quality-<env>   live keys present, reload counts, unique keys
                            4. commit                 DynamoDB aspire-ingest-state-<env>: watermark, status
                            ✗  any failure            SNS aspire-ingest-alerts-<env>, nothing committed
```

Databases: `aspire_bronze` (raw payloads, `raw_entity`), `aspire_silver` (one
table per collection plus child tables). Dev uses `dev_aspire_*` with the
schedules off. Credentials: Secrets Manager `aspire/dkc/client`, JSON
`{"client_id": "...", "secret": "..."}` (the same keys as the laptop's
`ASPIRE_CLIENT_ID` / `ASPIRE_SECRET`). Aspire tokens are client-credential
tokens, so there is no shared refresh token and no API lease.

## How a run decides what to load

| State row in `aspire-ingest-state-<env>` | Path |
|---|---|
| none, or run input `{"mode": "full"}` | **backfill**: every record, keyset pages (`<Key> gt <last>`, 1,000 per page) |
| registry `mode: full` | **full**: every record, every run (collections with no change timestamp) |
| `status: incremental` | **incremental**: `<updated> ge <watermark>` |

The watermark committed for a run is **midnight UTC of the day before the run**.
Some change stamps are date-only (`WorkTicketTimes.LastModifiedDateTime` reads
`…T00:00:00Z` for an afternoon edit), so a time-of-day watermark would miss
same-day edits. Each run re-reads about a day and a half of changes; MERGE makes
that harmless.

**Deletes.** Aspire has no change feed. Every run snapshots the live keys of
each incremental collection (`$select=<Key>`) *before* reading changes. The
merge soft-deletes silver rows missing from the snapshot (`is_deleted`,
`deleted_at`); the quality gate fails if a snapshotted key is missing from
silver. Full collections are replaced, so deletes need nothing.

## Silver tables

Columns are derived from the data, not written by hand (Opportunities alone has
122 fields): `InvoiceID` → `invoice_id`, booleans → `boolean`, `…ID` integers →
`bigint`, other numbers → `decimal(18,6)`, ISO timestamps → `timestamp` (UTC),
nested objects → JSON strings. A type is decided once, when the column first
appears; after that the Iceberg table's type wins, and a new API field becomes a
new column. A value that does not fit its column is written as null and counted
in the merge log (the full record is always in `_raw`).

Nested arrays listed under `children` get their own table, one row per element,
joined on `_parent_id` (the parent's key), replaced whenever the parent changes:

| Parent | Child tables |
|---|---|
| `opportunity` | `opportunity_revision`, `opportunity_billing` |
| `work_ticket` | `work_ticket_revenue` |
| `invoice` | `invoice_opportunity` |
| `payment` | `payment_allocation` |
| `receipt` | `receipt_item`, `receipt_extra_cost` |
| `property` | `property_contact` (the standalone PropertyContacts endpoint pages unreliably; the nested array is complete) |

**Never stored** (`drop_fields`): contacts' employee PIN, HR notes, home address,
home phone and signature; crew GPS coordinates on `ClockTimes` and
`WorkTicketTimes`. Base64 images pasted into rich text (opportunity proposals:
69 records, up to 18 MB each) are replaced with `data:image/omitted`; the text
is kept.

## Operating it

```bash
export AWS_PROFILE=dkc AWS_REGION=us-east-2
SFN=$(terraform -chdir=pipeline/infra/terraform/envs/prod output -raw aspire_state_machine_arn)

# first load / re-backfill named collections
aws stepfunctions start-execution --state-machine-arn "$SFN" --name "backfill-$(date +%Y%m%d-%H%M)" \
  --input '{"mode":"auto"}'
aws stepfunctions start-execution --state-machine-arn "$SFN" --name "refull-$(date +%Y%m%d-%H%M)" \
  --input '{"mode":"full","entities":["Invoices"]}'
```

Quality reports: `s3://dkc-lake-<env>-429870640818/bronze/aspire/_quality/<run_id>.json`.

Dry run on the laptop, no AWS (uses your Keychain `ASPIRE_*` exports, writes the
bronze layout to a folder):

```bash
PYTHONPATH=app/src python -m dkc_finance_mart.pipeline.aspire.extract --out /tmp/aspire --entities Invoices,Divisions
```

**Add a collection:** add a line to `config/aspire_entities.yml` (key, mode, and
`updated` for incremental), push. The next run backfills it.

## Tie-outs against QBO

Athena views in `qbo_gold`, defined in `gold/views/*.sql` and applied with
the QBO gold views (deploy workflow, or
`python -m dkc_finance_mart.pipeline.qbo.gold --env prod`). They follow the
rules of the CLI reconciliations in `app/` but read the lake, so they
cover all history at once. `gold-workbook` exports them as sheets.

| View | Aspire side | QBO side | `status` |
|---|---|---|---|
| `tieout_over_under_monthly` | invoiced revenue (InvoiceRevenues, ex tax) − earned revenue (WorkTicketRevenues) | journal-entry movement on Over/Under Aspire, credit-positive | `TIED` (within 1.00), `DIFFERENCE`, `NOT_POSTED` (month-end journal not in QBO yet) |
| `tieout_ar_rollforward_monthly` | non-void invoices − payment allocations (credit memos split out) | A/R movement for the Aspire customer: month-end export JE, other JEs, payments | same as above |
| `tieout_receipt_bill` | approved receipt (revisions resolved against the bill) | bill whose PrivateNote says `Aspire Receipt Number: <n>` | `MATCHED`, `ROUNDING` (≤ 0.05), `AMOUNT_VARIANCE`, `AMBIGUOUS`, `MISSING_IN_QBO` (synced, no bill), `NOT_SYNCED`, `DUPLICATE_BILLS`, `ORPHAN_IN_QBO`, `RECEIPT_NOT_APPROVED` |
| `tieout_deposit` | bank deposit | deposit lines whose CheckNum is the BankDepositID, within 7 days | `MATCHED`, `ROUNDING` (≤ 1.00), `AMOUNT_VARIANCE`, `MISSING_IN_QBO`, `PENDING` (not sent), `QBO_ONLY` (review, not a break) |
| `tieout_summary_monthly` | | | one row per tie-out per month, with a break count |

`is_break` marks the receipt and deposit rows that need a look. Things learned
building them (2026-12-17):

- **Over/Under is earned vs invoiced, not RevenueVariances.** The 170
  RevenueVariance rows are occasional manual adjustments; the monthly journal is
  invoiced − earned, which tracks QBO within a few hundred dollars most months.
  The rest is Aspire recalculating history after QBO's journal was posted (10–26
  days after month end); `aspire_earned_created_after_posting` shows the part
  that comes from revenue rows created later.
- **A/R moves on timing.** The cash leg swings month to month (allocation date
  vs QBO payment date) and largely cancels; `cumulative_difference` shows the
  running gap.
- **Deposit references come from the raw JSON.** Payment-linked QBO deposit
  lines have no `DetailType`, so the silver `deposit_line.check_num` is empty for
  them, and CheckNum also holds check numbers back to 1999, hence the 7-day window.
- **`receipt_number` is `decimal` in silver** (only `…ID` fields are inferred as
  integers); the view casts it to bigint.

### Month-end close

Three more views turn the bookkeeper's EOM checklist (`EOM Tasks Checklist - SAAS`)
into queries. `close_checklist_monthly` has one row per month per check, with the
task number from the checklist:

| Task | `check_name` | Aspire side | QBO side |
|---|---|---|---|
| 3 | `receipts_vs_inventory_bills` | approved receipts by vendor-invoice month | bills into the `accounts.inventory_holding` accounts |
| 42 | `inventory_holding_cleared` | | holding net movement after the export JE (should be 0) |
| 31 | `invoiced_vs_export` | non-void invoices | export JE debit to A/R |
| 32 | `deposits_vs_qbo_payments` | bank deposits | Aspire System payments |
| 32 | `payments_vs_deposits` | payments (not credit memos) vs deposits, both Aspire; a gap is `TIMING` | |
| 41 | `ar_movement` | from `tieout_ar_rollforward_monthly` | |
| 45 | `over_under` | from `tieout_over_under_monthly` | |

`close_exceptions` lists the records behind the housekeeping tasks (2, 6/7, 11,
17, 18, 19, 28, 32); the checklist counts them per month as `OPEN_ITEMS`. Detail for
receipts vs bills is in `close_inventory_holding_monthly` and `tieout_receipt_bill`.
SingleOps vs QB sales (no SingleOps data yet) and the journal-entry drafts are not
covered.

## Not built yet

- The CLI reconciliations in `app/` still read the live API; they could
  read these views instead.
