# Three Glue 5.x Spark jobs (Python 3.11), all running the dkc_finance_mart wheel
# built from var.artifact_sha.
#
#   qbo-extract-<env>   driver-only, the only QBO caller, holds the API lease
#   qbo-merge-<env>     one entity per run, bronze JSONL -> Iceberg
#   qbo-quality-<env>   gate before watermarks are committed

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
  name               = "qbo-glue-${var.env}"
  assume_role_policy = data.aws_iam_policy_document.glue_trust.json
}

# Deliberately NOT the AWSGlueServiceRole managed policy: it grants glue:* on
# every resource, which would let dev jobs rewrite prod catalog entries.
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
    sid       = "Lake"
    actions   = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject", "s3:ListBucket", "s3:GetBucketLocation"]
    resources = [aws_s3_bucket.lake.arn, "${aws_s3_bucket.lake.arn}/*"]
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
      "arn:aws:glue:${var.region}:${var.account_id}:database/${var.db_prefix}qbo_*",
      "arn:aws:glue:${var.region}:${var.account_id}:table/${var.db_prefix}qbo_*/*",
    ]
  }
  statement {
    sid       = "QboClientKeys"
    actions   = ["secretsmanager:GetSecretValue"]
    resources = [var.client_secret_arn]
  }
  statement {
    # Read AND write: TokenManager writes back rotated refresh tokens. This is
    # the one resource dev and prod share by design (one production token).
    sid       = "SharedRefreshToken"
    actions   = ["secretsmanager:GetSecretValue", "secretsmanager:PutSecretValue", "secretsmanager:DescribeSecret"]
    resources = [var.refresh_token_secret_arn]
  }
  statement {
    sid       = "ApiLease"
    actions   = ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem"]
    resources = [var.lease_table_arn]
  }
  statement {
    # qbo-reports runs the TB tie check (gold.tb_tie_check) through Athena after
    # each snapshot. Results land in the lake bucket's athena-results/ prefix.
    sid       = "AthenaTieCheck"
    actions   = ["athena:StartQueryExecution", "athena:GetQueryExecution", "athena:GetQueryResults", "athena:GetWorkGroup"]
    resources = [aws_athena_workgroup.finance.arn]
  }
  statement {
    sid       = "IngestState"
    actions   = ["dynamodb:GetItem"]
    resources = [aws_dynamodb_table.state.arn]
  }
}

resource "aws_iam_role_policy" "glue" {
  name   = "qbo-glue-${var.env}"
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
    "--lake_bucket"                      = local.lake_bucket
    "--run_id"                           = "manual"
  }
}

resource "aws_glue_job" "extract" {
  name              = "qbo-extract-${var.env}"
  description       = "QBO API -> S3 bronze JSONL + manifest. Only QBO caller; holds the shared API lease."
  role_arn          = aws_iam_role.glue.arn
  glue_version      = var.glue_version
  worker_type       = "G.1X"
  number_of_workers = 2 # glueetl minimum; the work happens on the driver
  timeout           = 60
  max_retries       = 0

  command {
    name            = "glueetl"
    python_version  = "3"
    script_location = "${local.artifact_base}/glue/jobs/qbo_extract.py"
  }

  execution_property {
    max_concurrent_runs = 2 # overlapping executions queue on the lease, not here
  }

  default_arguments = merge(local.glue_common_args, {
    "--registry_file"    = "${local.artifact_base}/config/qbo_entities.yml"
    "--accounts_file"    = "${local.artifact_base}/config/accounts.yml"
    "--state_table"      = aws_dynamodb_table.state.name
    "--lease_table"      = var.lease_table_name
    "--client_secret_id" = var.client_secret_name
    "--mode"             = "auto"
    "--entities"         = "[]"
    "--id_sweep"         = "false"
  })
}

resource "aws_glue_job" "merge" {
  name              = "qbo-merge-${var.env}"
  description       = "One entity's bronze files from a run -> Iceberg bronze + silver."
  role_arn          = aws_iam_role.glue.arn
  glue_version      = var.glue_version
  worker_type       = "G.1X"
  number_of_workers = 2
  timeout           = 60
  max_retries       = 0

  command {
    name            = "glueetl"
    python_version  = "3"
    script_location = "${local.artifact_base}/glue/jobs/qbo_merge.py"
  }

  execution_property {
    max_concurrent_runs = var.merge_concurrency * 2
  }

  default_arguments = merge(local.glue_common_args, {
    "--entity"    = "Account"
    "--bronze_db" = local.bronze_db
    "--silver_db" = local.silver_db
    "--warehouse" = local.warehouse
  })
}

resource "aws_glue_job" "quality" {
  name              = "qbo-quality-${var.env}"
  description       = "Quality gate: count tie, JE balance; weekly Iceberg maintenance."
  role_arn          = aws_iam_role.glue.arn
  glue_version      = var.glue_version
  worker_type       = "G.1X"
  number_of_workers = 2
  timeout           = 60
  max_retries       = 0

  command {
    name            = "glueetl"
    python_version  = "3"
    script_location = "${local.artifact_base}/glue/jobs/qbo_quality.py"
  }

  execution_property {
    max_concurrent_runs = 2
  }

  default_arguments = merge(local.glue_common_args, {
    "--bronze_db"       = local.bronze_db
    "--silver_db"       = local.silver_db
    "--warehouse"       = local.warehouse
    "--maintenance"     = "false"
    "--count_tolerance" = "0"
  })
}
