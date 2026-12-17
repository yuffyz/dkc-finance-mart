"""Glue job: QBO API -> S3 bronze JSONL + run manifest.

Driver-only. The only job that talks to Intuit, and it holds the shared API
lease for its whole run, so dev, prod and the laptop never refresh the shared
token at the same time. If the lease is busy it waits up to 30 minutes.

Arguments (set by Terraform defaults and overridden per run by Step Functions):
  --env --run_id --mode (auto|full) --entities (JSON list, [] = all) --id_sweep
  --lake_bucket --state_table --lease_table --client_secret_id
  --registry_file --accounts_file   (s3:// URIs of the build's config files)
"""

import os
import sys

from awsglue.utils import getResolvedOptions

from dkc_finance_mart.connectors.config import load_settings
from dkc_finance_mart.connectors.qbo.client import QBOClient
from dkc_finance_mart.connectors.qbo.lease import ApiLease
from dkc_finance_mart.pipeline import runtime
from dkc_finance_mart.pipeline.qbo.extract import DynamoStateStore, S3Sink, run_extract
from dkc_finance_mart.pipeline.qbo.registry import load_registry, select

ARGS = [
    "JOB_NAME", "env", "run_id", "mode", "entities", "id_sweep", "lake_bucket",
    "state_table", "lease_table", "client_secret_id", "registry_file", "accounts_file",
]


def main() -> None:
    runtime.setup_logging()
    args = getResolvedOptions(sys.argv, ARGS)

    # The token lives in Secrets Manager; the lease table guards its rotation.
    os.environ["SECRET_BACKEND"] = "aws"
    os.environ["QBO_API_LEASE_TABLE"] = args["lease_table"]
    os.environ["DKC_ENV"] = args["env"]
    runtime.export_qbo_client_credentials(args["client_secret_id"])

    registry_path = runtime.download_s3_uri(args["registry_file"])
    accounts_path = runtime.download_s3_uri(args["accounts_file"])
    specs = select(load_registry(registry_path), runtime.parse_entities(args["entities"]))
    settings = load_settings(accounts_path)

    holder = f"{args['env']}/{args['run_id']}"
    with ApiLease.from_env(holder=holder).hold(wait_seconds=1800):
        client = QBOClient(settings=settings)
        run_extract(
            client=client,
            specs=specs,
            state_store=DynamoStateStore(args["state_table"]),
            sink=S3Sink(args["lake_bucket"]),
            bucket=args["lake_bucket"],
            run_id=args["run_id"],
            env=args["env"],
            mode=args["mode"],
            id_sweep=runtime.parse_bool(args["id_sweep"]),
        )


if __name__ == "__main__":
    main()
