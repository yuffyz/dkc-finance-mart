"""Glue job: QBO report endpoints -> S3 bronze JSON + Iceberg snapshot tables.

For one snapshot date (default: yesterday, America/New_York) it requests every
enabled report and variant in pipeline/config/qbo_reports.yml, under the shared
API lease, then releases the lease before any Spark work. Each report must tie
to its own totals (reports.check_report) before anything is written; one bad
report fails the job and nothing is written for any report.

Writes are idempotent: qbo_silver.rpt_<report> is overwritten for
snapshot_date = <as_of> only, in one Iceberg commit per table.

Arguments:
  --env --run_id --as_of (YYYY-MM-DD, or '' / 'yesterday') --reports (JSON list, [] = all)
  --lake_bucket --silver_db --warehouse --lease_table --client_secret_id
  --reports_file --accounts_file   (s3:// URIs of the build's config files)
"""

import gzip
import json
import logging
import os
import sys
from datetime import date

import boto3
from awsglue.utils import getResolvedOptions

from dkc_finance_mart.connectors.config import load_settings
from dkc_finance_mart.connectors.qbo.client import QBOClient
from dkc_finance_mart.connectors.qbo.lease import ApiLease
from dkc_finance_mart.pipeline import reports, runtime, sql
from dkc_finance_mart.pipeline.flatten import ddl

log = logging.getLogger("qbo_reports")

ARGS = [
    "JOB_NAME", "env", "run_id", "as_of", "reports", "lake_bucket", "silver_db", "warehouse",
    "lease_table", "client_secret_id", "reports_file", "accounts_file",
]


def resolve_as_of(value: str, tz: str) -> date:
    value = (value or "").strip().lower()
    if value in {"", "yesterday", "none", "null"}:
        return reports.default_as_of(tz)
    return date.fromisoformat(value)


def fetch_all(client, specs, as_of, fy_month):
    """[(spec, request, raw_json)] for every report and variant."""
    out = []
    for spec in specs:
        for req in reports.plan_requests(spec, as_of, fy_month):
            log.info("Requesting %s/%s %s", req.report, req.variant, req.params)
            out.append((spec, req, client.report(req.report, **req.params)))
    return out


def main() -> None:
    runtime.setup_logging()
    args = getResolvedOptions(sys.argv, ARGS)
    os.environ["SECRET_BACKEND"] = "aws"
    os.environ["QBO_API_LEASE_TABLE"] = args["lease_table"]
    os.environ["DKC_ENV"] = args["env"]
    runtime.export_qbo_client_credentials(args["client_secret_id"])

    config = reports.load_reports_config(runtime.download_s3_uri(args["reports_file"]))
    settings = load_settings(runtime.download_s3_uri(args["accounts_file"]))
    specs = reports.select_reports(config, runtime.parse_entities(args["reports"]))
    as_of = resolve_as_of(args["as_of"], config.timezone)
    run_id, bucket = args["run_id"], args["lake_bucket"]
    log.info("Snapshot date %s, reports %s", as_of, [s.name for s in specs])

    # 1. QBO calls, under the lease. Released before Spark starts.
    with ApiLease.from_env(holder=f"{args['env']}/{run_id}").hold(wait_seconds=1800):
        fetched = fetch_all(QBOClient(settings=settings), specs, as_of, config.fiscal_year_start_month)

    # 2. Land raw JSON (kept even if a check below fails, for diagnosis).
    s3 = boto3.client("s3")
    for _spec, req, raw in fetched:
        s3.put_object(
            Bucket=bucket,
            Key=reports.bronze_key(req.report, as_of, req.variant),
            Body=gzip.compress(json.dumps({"request": req.params, "run_id": run_id, "report": raw}).encode()),
            ContentType="application/json",
            ContentEncoding="gzip",
        )

    # 3. Flatten and tie out every report before writing any of them.
    by_report: dict[str, list] = {}
    problems: list[str] = []
    for spec, req, raw in fetched:
        flat = reports.flatten_report(raw)
        problems += [f"{p} (variant {req.variant})" for p in reports.check_report(spec.name, flat)]
        by_report.setdefault(spec.name, []).append((spec, req, flat))
        log.info("%s/%s: %d rows", req.report, req.variant, len(flat.rows))
    if problems:
        raise reports.ReportCheckFailed("Report tie-out failed, nothing written:\n  " + "\n  ".join(problems))

    # 4. One overwrite per table, scoped to this snapshot date.
    spark = runtime.spark_session("qbo_reports", args["warehouse"])
    from pyspark.sql import functions as F

    for items in by_report.values():
        spec = items[0][0]
        target = sql.fq(args["silver_db"], spec.table)
        wanted = reports.merged_schema([flat for _, _, flat in items])
        spark.sql(sql.create_table(target, wanted, "snapshot_date"))
        existing = {f.name for f in spark.table(target).schema.fields}
        alter = sql.add_columns(target, existing, wanted)
        if alter:
            log.info("Adding columns to %s: %s", target, alter)
            spark.sql(alter)
        schema = [(f.name, f.dataType.simpleString()) for f in spark.table(target).schema.fields]
        columns = [c for c, _ in schema]

        rows = []
        for _spec, req, flat in items:
            rows += reports.snapshot_rows(flat, snapshot_date=as_of, variant=req.variant,
                                          run_id=run_id, table_columns=columns)
        df = spark.createDataFrame(rows, ddl(schema))
        df.writeTo(target).overwrite(F.col("snapshot_date") == F.lit(as_of.isoformat()).cast("date"))
        log.info("%s: wrote %d rows for %s", target, len(rows), as_of)


if __name__ == "__main__":
    main()
