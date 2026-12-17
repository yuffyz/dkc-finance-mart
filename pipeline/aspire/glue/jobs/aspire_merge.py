"""Glue job: every collection's bronze files from a run -> Iceberg bronze + silver.

One job run handles the whole manifest (Aspire is small: ~540k rows in total),
so a daily run pays one Spark start, not thirty.

  backfill / full   replace the silver table and its child tables
  incremental       MERGE on the key; replace child rows of changed parents
  key snapshot      soft-delete rows whose key Aspire no longer returns

Columns follow the data (see pipeline/aspire/flatten.py): a field new to the API
becomes a new column; an existing column keeps its type.

Arguments: --env --run_id --lake_bucket --bronze_db --silver_db --warehouse
"""

import gzip
import json
import sys
from datetime import datetime, timezone

import boto3
from awsglue.utils import getResolvedOptions

from dkc_finance_mart.pipeline import runtime, sql
from dkc_finance_mart.pipeline.aspire import flatten
from dkc_finance_mart.pipeline.aspire.extract import MANIFEST_PREFIX

ARGS = ["JOB_NAME", "env", "run_id", "lake_bucket", "bronze_db", "silver_db", "warehouse"]
s3 = boto3.client("s3")


def read_jsonl(bucket, key):
    body = s3.get_object(Bucket=bucket, Key=key)["Body"].read()
    return [json.loads(line) for line in gzip.decompress(body).decode("utf-8").splitlines() if line]


def table_types(spark, target):
    """{column: type} of an existing table, in table order; {} if it does not exist."""
    from pyspark.sql.utils import AnalysisException

    try:
        fields = spark.table(target).schema.fields
    except AnalysisException:
        return {}
    return {f.name: f.dataType.simpleString() for f in fields}


def ensure(spark, target, cols, existing):
    schema = flatten.schema(cols)
    if not existing:
        spark.sql(sql.create_table(target, schema))
        return
    alter = sql.add_columns(target, set(existing), schema)
    if alter:
        print(f"Adding columns to {target}: {alter}")
        spark.sql(alter)


def frame(spark, rows, cols, view):
    df = spark.createDataFrame(rows, sql.ddl(flatten.schema(cols)))
    df.createOrReplaceTempView(view)
    return df


def merge_entry(spark, args, bucket, entry):
    entity, path = entry["entity"], entry["path"]
    key_cols = entry["key_columns"]
    header_t = sql.fq(args["silver_db"], entry["table"])
    envs = [e for f in entry["files"] for e in read_jsonl(bucket, f)]
    print(f"{entity}: path={path} files={len(entry['files'])} records={len(envs)}")

    if envs:
        spark.createDataFrame([flatten.bronze_row(e) for e in envs], sql.ddl(flatten.BRONZE_COLUMNS)) \
            .writeTo(sql.fq(args["bronze_db"], "raw_entity")).append()
    latest = flatten.latest(envs)
    stats = flatten.Stats()

    existing = table_types(spark, header_t)
    cols = flatten.header_columns(entry["key"], entry["children"], [e["payload"] for e in latest], existing)
    ensure(spark, header_t, cols, existing)
    frame(spark, [flatten.header_row(cols, e, stats) for e in latest], cols, "src_headers")
    replace = path in ("backfill", "full")
    if replace:
        spark.sql(sql.overwrite(header_t, "src_headers", flatten.schema(cols)))
    elif latest:
        spark.sql(sql.merge_by_key(header_t, "src_headers", key_cols, flatten.schema(cols)))

    parent_key = entry["key"][0]
    changed = [(flatten.convert(e["payload"].get(parent_key), "bigint"),) for e in latest]
    spark.createDataFrame(changed, f"`{flatten.PARENT_COLUMN}` bigint").createOrReplaceTempView("changed_parents")
    for field, table in entry["children"].items():
        child_t = sql.fq(args["silver_db"], table)
        items = [i for e in latest for i in (e["payload"].get(field) or []) if isinstance(i, dict)]
        c_existing = table_types(spark, child_t)
        ccols = flatten.child_columns(items, c_existing)
        ensure(spark, child_t, ccols, c_existing)
        rows = [r for e in latest for r in flatten.child_rows(ccols, field, e, parent_key, stats)]
        frame(spark, rows, ccols, "src_children")
        if replace:
            spark.sql(sql.overwrite(child_t, "src_children", flatten.schema(ccols)))
        elif latest:
            spark.sql(sql.delete_lines_for(child_t, "changed_parents", parent=flatten.PARENT_COLUMN))
            spark.sql(sql.insert_into(child_t, "src_children", flatten.schema(ccols)))
        print(f"{entity}.{field} -> {table}: {len(rows)} rows")

    if entry.get("ids_file"):
        live = set(runtime.read_json_s3(bucket, entry["ids_file"]))
        # Rows read in this run are live even if created after the key snapshot.
        live |= {c[0] for c in changed if c[0] is not None}
        key = key_cols[0]
        spark.createDataFrame([(i,) for i in live], f"`{key}` bigint").createOrReplaceTempView("live_ids")
        missing = [r[key] for r in spark.sql(sql.sweep_missing(header_t, "live_ids", key=key)).collect()]
        print(f"{entity}: {len(missing)} rows no longer in Aspire")
        if missing:
            now = datetime.now(timezone.utc)
            spark.createDataFrame([(i, now, args["run_id"]) for i in missing],
                                  f"`{key}` bigint, deleted_at timestamp, _run_id string") \
                .createOrReplaceTempView("src_deletes")
            spark.sql(sql.mark_deleted(header_t, "src_deletes", key=key))
            spark.createDataFrame([(i,) for i in missing], f"`{flatten.PARENT_COLUMN}` bigint") \
                .createOrReplaceTempView("deleted_parents")
            for table in entry["children"].values():
                spark.sql(sql.delete_lines_for(sql.fq(args["silver_db"], table), "deleted_parents",
                                               parent=flatten.PARENT_COLUMN))
    if stats.bad:
        print(f"WARN {entity}: values that did not fit their column (null in silver, kept in _raw): {stats.bad}")
    return {"entity": entity, "records": len(envs), "unconvertible": stats.bad}


def main() -> None:
    runtime.setup_logging()
    args = getResolvedOptions(sys.argv, ARGS)
    bucket, run_id = args["lake_bucket"], args["run_id"]
    manifest = runtime.read_manifest(bucket, run_id, prefix=MANIFEST_PREFIX)
    spark = runtime.spark_session("aspire_merge", args["warehouse"])
    spark.sql(sql.create_table(sql.fq(args["bronze_db"], "raw_entity"), flatten.BRONZE_COLUMNS,
                               ["entity", "days(extracted_at)"]))
    for entry in manifest["entities"]:
        merge_entry(spark, args, bucket, entry)
    print(f"Merge complete: {len(manifest['entities'])} collections")


if __name__ == "__main__":
    main()
