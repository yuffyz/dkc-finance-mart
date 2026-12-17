"""Glue job: one entity's bronze files from a run -> Iceberg bronze + silver.

  backfill / full   replace the silver header (and line) table
  incremental       MERGE headers on id; replace lines per changed transaction;
                    soft-delete CDC deletes
  id sweep          soft-delete rows whose Id QBO no longer returns

Arguments: --env --run_id --entity --lake_bucket --bronze_db --silver_db --warehouse
"""

import json
import sys
from datetime import datetime, timezone

from awsglue.utils import getResolvedOptions

from dkc_finance_mart.pipeline import runtime, sql
from dkc_finance_mart.pipeline.qbo import flatten

ARGS = ["JOB_NAME", "env", "run_id", "entity", "lake_bucket", "bronze_db", "silver_db", "warehouse"]


def ensure_table(spark, target, columns, partition=None):
    spark.sql(sql.create_table(target, columns, partition))
    existing = {f.name for f in spark.table(target).schema.fields}
    alter = sql.add_columns(target, existing, columns)
    if alter:
        print(f"Adding columns to {target}: {alter}")
        spark.sql(alter)


def main() -> None:
    runtime.setup_logging()
    args = getResolvedOptions(sys.argv, ARGS)
    entity, run_id, bucket = args["entity"], args["run_id"], args["lake_bucket"]

    manifest = runtime.read_manifest(bucket, run_id)
    entry = runtime.manifest_entry(manifest, entity)
    spark = runtime.spark_session(f"qbo_merge_{entity}", args["warehouse"])
    sc = spark.sparkContext

    bronze = sql.fq(args["bronze_db"], "raw_entity")
    header_t = sql.fq(args["silver_db"], entry["table"])
    line_t = sql.fq(args["silver_db"], entry["line_table"]) if entry.get("line_table") else None
    header_cols = flatten.header_columns(entity)

    ensure_table(spark, bronze, flatten.BRONZE_COLUMNS, ["entity", "days(extracted_at)"])
    ensure_table(spark, header_t, header_cols, entry.get("partition"))
    if line_t:
        ensure_table(spark, line_t, flatten.LINE_COLUMNS, "years(txn_date)")

    path = entry["path"]
    files = [f"s3://{bucket}/{k}" for k in entry["files"]]
    print(f"{entity}: path={path} files={len(files)} records={entry['records']}")

    if files:
        envs = sc.textFile(",".join(files)).map(json.loads).cache()
        spark.createDataFrame(envs.map(flatten.bronze_row), flatten.ddl(flatten.BRONZE_COLUMNS)) \
            .writeTo(bronze).append()
        # A record can appear twice in one run (query + CDC); keep the newest.
        latest = (
            envs.keyBy(lambda e: e["id"])
            .reduceByKey(lambda a, b: a if flatten.envelope_order_key(a) >= flatten.envelope_order_key(b) else b)
            .values()
            .cache()
        )
    else:
        latest = sc.emptyRDD()

    upserts = latest.filter(lambda e: e["op"] == "upsert")
    deletes = latest.filter(lambda e: e["op"] == "delete")

    headers = spark.createDataFrame(
        upserts.map(lambda e: flatten.header_row(entity, e["payload"], e)), flatten.ddl(header_cols)
    )
    headers.createOrReplaceTempView("src_headers")
    if line_t:
        lines = spark.createDataFrame(
            upserts.flatMap(lambda e: flatten.line_rows(entity, e["payload"], e)),
            flatten.ddl(flatten.LINE_COLUMNS),
        )
        lines.createOrReplaceTempView("src_lines")

    if path in ("backfill", "full"):
        spark.sql(sql.overwrite(header_t, "src_headers", header_cols))
        if line_t:
            spark.sql(sql.overwrite(line_t, "src_lines", flatten.LINE_COLUMNS))
    elif files:
        spark.sql(sql.merge_by_key(header_t, "src_headers", ["id"], header_cols))
        if line_t:
            spark.createDataFrame(upserts.map(lambda e: (e["id"],)), "txn_id string") \
                .createOrReplaceTempView("changed_txns")
            spark.sql(sql.delete_lines_for(line_t, "changed_txns"))
            spark.sql(sql.insert_into(line_t, "src_lines", flatten.LINE_COLUMNS))

        del_rows = deletes.map(lambda e: (e["id"], flatten.to_timestamp(e.get("updated_at")), e["run_id"]))
        if not del_rows.isEmpty():
            spark.createDataFrame(del_rows, "id string, deleted_at timestamp, _run_id string") \
                .createOrReplaceTempView("src_deletes")
            spark.sql(sql.mark_deleted(header_t, "src_deletes"))
            if line_t:
                spark.sql(sql.mark_lines_deleted(line_t, "src_deletes"))

    if entry.get("ids_file") and path == "incremental":
        live_ids = runtime.read_json_s3(bucket, entry["ids_file"])
        spark.createDataFrame([(i,) for i in live_ids], "id string").createOrReplaceTempView("live_ids")
        missing = [r["id"] for r in spark.sql(sql.sweep_missing(header_t, "live_ids")).collect()]
        print(f"{entity}: ID sweep found {len(missing)} rows no longer in QBO")
        if missing:
            now = datetime.now(timezone.utc)
            spark.createDataFrame([(i, now, run_id) for i in missing],
                                  "id string, deleted_at timestamp, _run_id string") \
                .createOrReplaceTempView("src_deletes")
            spark.sql(sql.mark_deleted(header_t, "src_deletes"))
            if line_t:
                spark.sql(sql.mark_lines_deleted(line_t, "src_deletes"))

    print(f"{entity}: merge complete")


if __name__ == "__main__":
    main()
