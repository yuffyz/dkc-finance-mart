"""Glue job: data-quality gate before watermarks are committed.

Errors fail the job, so Step Functions never commits watermarks or flips an
entity to incremental. Warnings are reported only.

  error  count tie: silver live rows == QBO COUNT(*) captured at extract
  error  journal entries balance (sum of debits == sum of credits)
  warn   header total == sum of lines (bill, purchase, deposit). Legacy rows
         from 1999 on may not tie, and a permanent failure would block the
         pipeline, so this one only warns.

With --maintenance true (the weekly run), also compacts and expires snapshots.

Arguments: --env --run_id --lake_bucket --silver_db --bronze_db --warehouse
           --maintenance --count_tolerance
"""

import sys
from datetime import datetime, timedelta, timezone

from awsglue.utils import getResolvedOptions

from dkc_finance_mart.pipeline import runtime, sql
from dkc_finance_mart.pipeline.qbo import checks

ARGS = ["JOB_NAME", "env", "run_id", "lake_bucket", "silver_db", "bronze_db", "warehouse",
        "maintenance", "count_tolerance"]

HEADER_VS_LINES = {"bill", "purchase", "deposit"}


def main() -> None:
    runtime.setup_logging()
    args = getResolvedOptions(sys.argv, ARGS)
    bucket, run_id = args["lake_bucket"], args["run_id"]
    tolerance = int(args["count_tolerance"] or 0)
    manifest = runtime.read_manifest(bucket, run_id)
    spark = runtime.spark_session("qbo_quality", args["warehouse"])

    errors: list[str] = []
    warnings: list[str] = []
    results: list[dict] = []

    for entry in manifest["entities"]:
        header_t = sql.fq(args["silver_db"], entry["table"])
        line_t = sql.fq(args["silver_db"], entry["line_table"]) if entry.get("line_table") else None
        result = {"entity": entry["entity"], "path": entry["path"]}

        live = spark.sql(sql.live_count(header_t)).collect()[0]["n"]
        result["silver_live"] = live
        result["qbo_count"] = entry.get("qbo_count")
        if entry.get("qbo_count") is not None and abs(live - entry["qbo_count"]) > tolerance:
            errors.append(f"{entry['entity']}: silver has {live} live rows, QBO COUNT(*) was {entry['qbo_count']}")

        if entry["table"] == "journal_entry" and line_t:
            bad = spark.sql(checks.unbalanced_journal_entries(line_t)).limit(20).collect()
            result["unbalanced_je"] = len(bad)
            if bad:
                errors.append(f"journal_entry: {len(bad)}+ unbalanced entries, e.g. "
                              f"{[r['txn_id'] for r in bad[:5]]}")

        if entry["table"] in HEADER_VS_LINES and line_t:
            n = spark.sql(checks.header_vs_lines(header_t, line_t)).count()
            result["header_vs_lines_mismatches"] = n
            if n:
                warnings.append(f"{entry['table']}: {n} headers whose total != sum of lines")

        results.append(result)

    if runtime.parse_bool(args["maintenance"]):
        cutoff = (datetime.now(timezone.utc) - timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
        tables = [sql.fq(args["bronze_db"], "raw_entity")]
        for entry in manifest["entities"]:
            tables.append(sql.fq(args["silver_db"], entry["table"]))
            if entry.get("line_table"):
                tables.append(sql.fq(args["silver_db"], entry["line_table"]))
        for table in tables:
            for statement in sql.maintenance(table, cutoff):
                try:
                    spark.sql(statement).collect()
                except Exception as exc:  # noqa: BLE001 - housekeeping must not fail the run
                    warnings.append(f"maintenance on {table} failed: {exc}")

    report = {"run_id": run_id, "env": args["env"], "errors": errors, "warnings": warnings, "results": results}
    runtime.put_json_s3(bucket, f"bronze/qbo/_quality/{run_id}.json", report)
    for w in warnings:
        print(f"WARN  {w}")
    for e in errors:
        print(f"ERROR {e}")
    if errors:
        raise SystemExit(f"Quality gate failed for run {run_id}: {len(errors)} error(s); "
                         f"see s3://{bucket}/bronze/qbo/_quality/{run_id}.json")
    print(f"Quality gate passed: {len(results)} entities, {len(warnings)} warning(s)")


if __name__ == "__main__":
    main()
