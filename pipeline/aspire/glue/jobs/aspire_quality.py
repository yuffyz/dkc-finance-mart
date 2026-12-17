"""Glue job: data-quality gate before Aspire watermarks are committed.

Errors fail the job, so Step Functions commits nothing and the next run reads
from the same watermarks.

  error  every key in the run's live-key snapshot is a live row in silver
  error  full / backfill reloads: silver live rows == records extracted
  error  no duplicate keys in silver

With --maintenance true (the weekly run), also compacts and expires snapshots.

Arguments: --env --run_id --lake_bucket --silver_db --bronze_db --warehouse --maintenance
"""

import sys
from datetime import datetime, timedelta, timezone

from awsglue.utils import getResolvedOptions

from dkc_finance_mart.pipeline import runtime, sql
from dkc_finance_mart.pipeline.aspire.extract import MANIFEST_PREFIX, QUALITY_PREFIX

ARGS = ["JOB_NAME", "env", "run_id", "lake_bucket", "silver_db", "bronze_db", "warehouse", "maintenance"]


def main() -> None:
    runtime.setup_logging()
    args = getResolvedOptions(sys.argv, ARGS)
    bucket, run_id = args["lake_bucket"], args["run_id"]
    manifest = runtime.read_manifest(bucket, run_id, prefix=MANIFEST_PREFIX)
    spark = runtime.spark_session("aspire_quality", args["warehouse"])
    errors, warnings, results = [], [], []

    for entry in manifest["entities"]:
        name, table = entry["entity"], sql.fq(args["silver_db"], entry["table"])
        keys = ", ".join(f"`{sql.ident(k)}`" for k in entry["key_columns"])
        live = spark.sql(sql.live_count(table)).collect()[0]["n"]
        result = {"entity": name, "path": entry["path"], "silver_live": live,
                  "records": entry["records"], "live_count": entry.get("live_count")}

        dupes = spark.sql(f"SELECT {keys}, count(*) n FROM {table} GROUP BY {keys} HAVING count(*) > 1").count()
        if dupes:
            errors.append(f"{name}: {dupes} duplicate keys in silver")

        if entry.get("ids_file"):
            key = entry["key_columns"][0]
            ids = runtime.read_json_s3(bucket, entry["ids_file"])
            spark.createDataFrame([(i,) for i in ids], f"`{key}` bigint").createOrReplaceTempView("live_ids")
            missing = spark.sql(
                f"SELECT l.`{key}` FROM live_ids l LEFT ANTI JOIN "
                f"(SELECT `{key}` FROM {table} WHERE NOT coalesce(is_deleted, false)) t ON l.`{key}` = t.`{key}`"
            ).limit(20).collect()
            result["missing_from_silver"] = len(missing)
            if missing:
                errors.append(f"{name}: {len(missing)}+ live Aspire keys missing from silver, e.g. "
                              f"{[r[key] for r in missing[:5]]}")
            if live - len(ids) > 0:
                warnings.append(f"{name}: silver has {live - len(ids)} live rows beyond the key snapshot "
                                "(created during the run)")
        elif entry["path"] in ("full", "backfill") and live != entry["records"]:
            errors.append(f"{name}: silver has {live} live rows, the extract read {entry['records']}")
        results.append(result)

    if runtime.parse_bool(args["maintenance"]):
        cutoff = (datetime.now(timezone.utc) - timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
        tables = [sql.fq(args["bronze_db"], "raw_entity")]
        for entry in manifest["entities"]:
            tables += [sql.fq(args["silver_db"], t) for t in [entry["table"], *entry["children"].values()]]
        for table in tables:
            for statement in sql.maintenance(table, cutoff):
                try:
                    spark.sql(statement).collect()
                except Exception as exc:  # noqa: BLE001 - housekeeping must not fail the run
                    warnings.append(f"maintenance on {table} failed: {exc}")

    report = {"run_id": run_id, "env": args["env"], "errors": errors, "warnings": warnings, "results": results}
    runtime.put_json_s3(bucket, f"{QUALITY_PREFIX}/{run_id}.json", report)
    for w in warnings:
        print(f"WARN  {w}")
    for e in errors:
        print(f"ERROR {e}")
    if errors:
        raise SystemExit(f"Aspire quality gate failed for run {run_id}: {len(errors)} error(s); "
                         f"see s3://{bucket}/{QUALITY_PREFIX}/{run_id}.json")
    print(f"Aspire quality gate passed: {len(results)} collections, {len(warnings)} warning(s)")


if __name__ == "__main__":
    main()
