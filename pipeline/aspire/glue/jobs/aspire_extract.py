"""Glue job: Aspire API -> S3 bronze JSONL + run manifest.

Driver-only, serial; the only Aspire caller in the pipeline. Aspire uses
client-credential tokens (no shared refresh token), so unlike QBO there is no
API lease.

Arguments (Terraform defaults, overridden per run by Step Functions):
  --env --run_id --mode (auto|full) --entities (JSON list, [] = all)
  --lake_bucket --state_table --client_secret_id --registry_file
"""

import sys

from awsglue.utils import getResolvedOptions

from dkc_finance_mart.connectors.aspire.client import AspireClient
from dkc_finance_mart.pipeline import runtime
from dkc_finance_mart.pipeline.aspire.extract import run_extract
from dkc_finance_mart.pipeline.aspire.registry import load_registry, select
from dkc_finance_mart.pipeline.stores import DynamoStateStore, S3Sink

ARGS = ["JOB_NAME", "env", "run_id", "mode", "entities", "lake_bucket", "state_table",
        "client_secret_id", "registry_file"]


def main() -> None:
    runtime.setup_logging()
    args = getResolvedOptions(sys.argv, ARGS)
    # Secret `aspire/dkc/client` is JSON {"client_id": ..., "secret": ...}.
    runtime.export_secret_env(args["client_secret_id"], {"client_id": "ASPIRE_CLIENT_ID", "secret": "ASPIRE_SECRET"})
    specs = select(load_registry(runtime.download_s3_uri(args["registry_file"])),
                   runtime.parse_entities(args["entities"]))
    run_extract(
        client=AspireClient(),
        specs=specs,
        state_store=DynamoStateStore(args["state_table"]),
        sink=S3Sink(args["lake_bucket"]),
        bucket=args["lake_bucket"],
        run_id=args["run_id"],
        env=args["env"],
        mode=args["mode"],
    )


if __name__ == "__main__":
    main()
