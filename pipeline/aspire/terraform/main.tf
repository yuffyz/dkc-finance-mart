# Aspire ingestion: Aspire Cloud API -> S3 bronze -> Iceberg silver (aspire_silver).
#
#   aspire-extract-<env>   driver-only, the only Aspire caller
#   aspire-merge-<env>     all collections of a run, bronze JSONL -> Iceberg
#   aspire-quality-<env>   gate before watermarks are committed
#
# Shares the environment's lake bucket, artifacts build and Athena workgroup with
# the QBO pipeline; everything else (databases, state, role, jobs, alerts) is its own.

terraform {
  required_version = ">= 1.10"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }
}

locals {
  lake_arn      = "arn:aws:s3:::${var.lake_bucket}"
  bronze_db     = "${var.db_prefix}aspire_bronze"
  silver_db     = "${var.db_prefix}aspire_silver"
  warehouse     = "s3://${var.lake_bucket}/warehouse/"
  artifact_base = "s3://${var.artifacts_bucket}/qbo/${var.artifact_sha}"
}

# -- catalog -----------------------------------------------------------------------

resource "aws_glue_catalog_database" "bronze" {
  name         = local.bronze_db
  description  = "Aspire raw payloads (Iceberg, append-only). ${var.env}"
  location_uri = "${local.warehouse}${local.bronze_db}"
}

resource "aws_glue_catalog_database" "silver" {
  name         = local.silver_db
  description  = "Aspire typed, flattened current state (Iceberg). ${var.env}"
  location_uri = "${local.warehouse}${local.silver_db}"
}

# -- per-collection ingestion state (watermark, status) -------------------------------

resource "aws_dynamodb_table" "state" {
  name         = "aspire-ingest-state-${var.env}"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "entity"

  attribute {
    name = "entity"
    type = "S"
  }

  point_in_time_recovery {
    enabled = true
  }
}

# -- Glue ------------------------------------------------------------------------------

data "aws_iam_policy_document" "glue_trust" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["glue.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "glue" {
  name               = "aspire-glue-${var.env}"
  assume_role_policy = data.aws_iam_policy_document.glue_trust.json
}

data "aws_iam_policy_document" "glue" {
  statement {
    sid       = "JobLogs"
    actions   = ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents", "logs:AssociateKmsKey"]
    resources = ["arn:aws:logs:${var.region}:${var.account_id}:log-group:/aws-glue/*"]
  }
  statement {
    sid       = "JobMetrics"
    actions   = ["cloudwatch:PutMetricData"]
    resources = ["*"]
  }
  statement {
    # Aspire's own prefixes only: it cannot touch QBO bronze or QBO tables.
    sid     = "LakeObjects"
    actions = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"]
    resources = [
      "${local.lake_arn}/bronze/aspire/*",
      "${local.lake_arn}/warehouse/${local.bronze_db}/*",
      "${local.lake_arn}/warehouse/${local.silver_db}/*",
    ]
  }
  statement {
    sid       = "LakeList"
    actions   = ["s3:ListBucket", "s3:GetBucketLocation"]
    resources = [local.lake_arn]
  }
  statement {
    sid       = "Artifacts"
    actions   = ["s3:GetObject", "s3:ListBucket"]
    resources = ["arn:aws:s3:::${var.artifacts_bucket}", "arn:aws:s3:::${var.artifacts_bucket}/qbo/*"]
  }
  statement {
    sid = "CatalogThisEnv"
    actions = [
      "glue:GetDatabase", "glue:GetDatabases", "glue:GetTable", "glue:GetTables", "glue:CreateTable",
      "glue:UpdateTable", "glue:DeleteTable", "glue:GetPartition", "glue:GetPartitions",
      "glue:BatchCreatePartition", "glue:BatchGetPartition",
    ]
    resources = [
      "arn:aws:glue:${var.region}:${var.account_id}:catalog",
      "arn:aws:glue:${var.region}:${var.account_id}:database/${var.db_prefix}aspire_*",
      "arn:aws:glue:${var.region}:${var.account_id}:table/${var.db_prefix}aspire_*/*",
    ]
  }
  statement {
    sid       = "AspireClientKeys"
    actions   = ["secretsmanager:GetSecretValue"]
    resources = [var.client_secret_arn]
  }
  statement {
    sid       = "IngestState"
    actions   = ["dynamodb:GetItem"]
    resources = [aws_dynamodb_table.state.arn]
  }
}

resource "aws_iam_role_policy" "glue" {
  name   = "aspire-glue-${var.env}"
  role   = aws_iam_role.glue.id
  policy = data.aws_iam_policy_document.glue.json
}

locals {
  glue_common_args = {
    "--job-language"                     = "python"
    "--datalake-formats"                 = "iceberg"
    "--additional-python-modules"        = "${local.artifact_base}/dist/${var.wheel_name}"
    "--enable-metrics"                   = "true"
    "--enable-observability-metrics"     = "true"
    "--enable-continuous-cloudwatch-log" = "true"
    "--env"                              = var.env
    "--lake_bucket"                      = var.lake_bucket
    "--run_id"                           = "manual"
  }
  jobs = {
    extract = {
      description = "Aspire API -> S3 bronze JSONL + manifest. Only Aspire caller."
      script      = "aspire_extract.py"
      timeout     = 300 # a first backfill pages ~540k wide records at 1,000 per request
      args = {
        "--registry_file"    = "${local.artifact_base}/config/aspire_entities.yml"
        "--state_table"      = aws_dynamodb_table.state.name
        "--client_secret_id" = var.client_secret_name
        "--mode"             = "auto"
        "--entities"         = "[]"
      }
    }
    merge = {
      description = "Every collection of a run: bronze JSONL -> Iceberg bronze + silver."
      script      = "aspire_merge.py"
      timeout     = 90
      args = {
        "--bronze_db" = local.bronze_db
        "--silver_db" = local.silver_db
        "--warehouse" = local.warehouse
      }
    }
    quality = {
      description = "Quality gate: live keys present, reload counts, unique keys; weekly maintenance."
      script      = "aspire_quality.py"
      timeout     = 60
      args = {
        "--bronze_db"   = local.bronze_db
        "--silver_db"   = local.silver_db
        "--warehouse"   = local.warehouse
        "--maintenance" = "false"
      }
    }
  }
}

resource "aws_glue_job" "job" {
  for_each          = local.jobs
  name              = "aspire-${each.key}-${var.env}"
  description       = each.value.description
  role_arn          = aws_iam_role.glue.arn
  glue_version      = var.glue_version
  worker_type       = "G.1X"
  number_of_workers = 2
  timeout           = each.value.timeout
  max_retries       = 0

  command {
    name            = "glueetl"
    python_version  = "3"
    script_location = "${local.artifact_base}/glue/jobs/${each.value.script}"
  }

  execution_property {
    max_concurrent_runs = 1
  }

  default_arguments = merge(local.glue_common_args, each.value.args)
}
