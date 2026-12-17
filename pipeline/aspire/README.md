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
| `src/dkc_finance_mart/pipeline/aspire/` | registry, extract (plans, paging, key snapshot), flatten (schema inference) |
| `src/dkc_finance_mart/connectors/aspire/client.py` | API client: auth, retries, keyset and offset paging |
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
PYTHONPATH=src python -m dkc_finance_mart.pipeline.aspire.extract --out /tmp/aspire --entities Invoices,Divisions
```

**Add a collection:** add a line to `config/aspire_entities.yml` (key, mode, and
`updated` for incremental), push. The next run backfills it.

## Not built yet

- Gold views over `aspire_silver` (for example Aspire-vs-QBO tie-outs in Athena).
  The CLI reconciliations in `analytics/` still read the live API.
