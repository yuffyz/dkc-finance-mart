"""Glue-side plumbing shared by the QBO and Aspire jobs: secrets, Spark conf, manifest IO."""

from __future__ import annotations

import json
import logging
import os
import sys

log = logging.getLogger(__name__)

MANIFEST_PREFIX = "bronze/qbo/_manifests"   # QBO; Aspire passes its own prefix


def setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stdout,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        force=True,
    )


def export_secret_env(secret_id: str, mapping: dict[str, str], client=None) -> None:
    """Copy fields of a JSON secret into environment variables: {json key: env var}.

    The connectors read credentials from the environment, so exporting keeps
    them unchanged between the laptop (Keychain exports) and Glue.
    """
    if client is None:
        import boto3

        client = boto3.client("secretsmanager")
    data = json.loads(client.get_secret_value(SecretId=secret_id)["SecretString"])
    for key, env_var in mapping.items():
        os.environ[env_var] = data[key]


def export_qbo_client_credentials(secret_id: str, client=None) -> None:
    """Secret `qbo/dkc/client` {"client_id", "client_secret"} -> QBO_CLIENT_ID / QBO_CLIENT_SECRET."""
    export_secret_env(secret_id, {"client_id": "QBO_CLIENT_ID", "client_secret": "QBO_CLIENT_SECRET"}, client)


def iceberg_conf(warehouse: str) -> dict[str, str]:
    return {
        "spark.sql.extensions": "org.apache.iceberg.spark.extensions.IcebergSparkSessionExtensions",
        "spark.sql.catalog.glue_catalog": "org.apache.iceberg.spark.SparkCatalog",
        "spark.sql.catalog.glue_catalog.catalog-impl": "org.apache.iceberg.aws.glue.GlueCatalog",
        "spark.sql.catalog.glue_catalog.io-impl": "org.apache.iceberg.aws.s3.S3FileIO",
        "spark.sql.catalog.glue_catalog.warehouse": warehouse,
        # A backfill replaces the whole table: static overwrite, never dynamic.
        "spark.sql.sources.partitionOverwriteMode": "static",
        "spark.sql.session.timeZone": "UTC",
    }


def spark_session(app: str, warehouse: str):
    from pyspark.sql import SparkSession

    builder = SparkSession.builder.appName(app)
    for key, value in iceberg_conf(warehouse).items():
        builder = builder.config(key, value)
    return builder.getOrCreate()


def read_json_s3(bucket: str, key: str, client=None) -> dict | list:
    import gzip

    if client is None:
        import boto3

        client = boto3.client("s3")
    body = client.get_object(Bucket=bucket, Key=key)["Body"].read()
    if key.endswith(".gz"):
        body = gzip.decompress(body)
    return json.loads(body)


def put_json_s3(bucket: str, key: str, data, client=None) -> None:
    if client is None:
        import boto3

        client = boto3.client("s3")
    client.put_object(Bucket=bucket, Key=key, Body=json.dumps(data, indent=1, default=str).encode(),
                      ContentType="application/json")


def download_s3_uri(uri: str, directory: str = "/tmp/dkc-config", client=None) -> str:
    """Copy s3://bucket/key to a local file and return its path.

    Plain local paths pass through unchanged (handy for local runs).
    """
    if not uri.startswith("s3://"):
        return uri
    bucket, _, key = uri[len("s3://"):].partition("/")
    if client is None:
        import boto3

        client = boto3.client("s3")
    os.makedirs(directory, exist_ok=True)
    local = os.path.join(directory, os.path.basename(key))
    client.download_file(bucket, key, local)
    return local


def read_manifest(bucket: str, run_id: str, client=None, prefix: str = MANIFEST_PREFIX) -> dict:
    return read_json_s3(bucket, f"{prefix}/{run_id}.json", client)


def manifest_entry(manifest: dict, entity: str) -> dict:
    for entry in manifest["entities"]:
        if entry["entity"] == entity:
            return entry
    raise KeyError(f"{entity} not in manifest for run {manifest.get('run_id')}")


def parse_bool(value: str | bool | None) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in {"1", "true", "yes"}


def parse_entities(value: str | None) -> list[str]:
    """--entities arrives as a JSON list string; '[]', '' or 'all' mean all."""
    if not value or value.strip().lower() in {"all", "[]", "null"}:
        return []
    parsed = json.loads(value)
    if isinstance(parsed, str):
        parsed = [parsed]
    return [str(e) for e in parsed]
