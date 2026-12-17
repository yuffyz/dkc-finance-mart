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
  lake_bucket   = "dkc-lake-${var.env}-${var.account_id}"
  bronze_db     = "${var.db_prefix}qbo_bronze"
  silver_db     = "${var.db_prefix}qbo_silver"
  gold_db       = "${var.db_prefix}qbo_gold"
  warehouse     = "s3://${local.lake_bucket}/warehouse/"
  artifact_base = "s3://${var.artifacts_bucket}/qbo/${var.artifact_sha}"
}

# -- lake bucket ---------------------------------------------------------------
#   bronze/qbo/...       raw JSONL, manifests, quality reports (expire after 400d)
#   warehouse/<db>/...   Iceberg tables (bronze raw_entity, silver, gold)
#   athena-results/      query results (expire after 30d)

resource "aws_s3_bucket" "lake" {
  bucket = local.lake_bucket
}

resource "aws_s3_bucket_versioning" "lake" {
  bucket = aws_s3_bucket.lake.id
  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "lake" {
  bucket = aws_s3_bucket.lake.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "aws:kms"
    }
    bucket_key_enabled = true
  }
}

resource "aws_s3_bucket_public_access_block" "lake" {
  bucket                  = aws_s3_bucket.lake.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_lifecycle_configuration" "lake" {
  bucket = aws_s3_bucket.lake.id

  rule {
    id     = "bronze-retention"
    status = "Enabled"
    filter {
      prefix = "bronze/"
    }
    expiration {
      days = var.bronze_retention_days
    }
  }

  rule {
    id     = "athena-results"
    status = "Enabled"
    filter {
      prefix = "athena-results/"
    }
    expiration {
      days = 30
    }
  }

  rule {
    # Iceberg rewrites files constantly; old versions are dead weight once
    # snapshots expire (the weekly maintenance run).
    id     = "noncurrent-versions"
    status = "Enabled"
    filter {}
    noncurrent_version_expiration {
      noncurrent_days = 14
    }
    abort_incomplete_multipart_upload {
      days_after_initiation = 2
    }
  }
}

# -- catalog -----------------------------------------------------------------------

resource "aws_glue_catalog_database" "bronze" {
  name         = local.bronze_db
  description  = "QBO raw payloads (Iceberg, append-only). ${var.env}"
  location_uri = "${local.warehouse}${local.bronze_db}"
}

resource "aws_glue_catalog_database" "silver" {
  name         = local.silver_db
  description  = "QBO typed, flattened current state (Iceberg). ${var.env}"
  location_uri = "${local.warehouse}${local.silver_db}"
}

resource "aws_glue_catalog_database" "gold" {
  name         = local.gold_db
  description  = "Excel-facing Athena views over silver. ${var.env}"
  location_uri = "${local.warehouse}${local.gold_db}"
}

# -- per-entity ingestion state (watermark, status) ------------------------------------
# Read by the extract job; written only by the Step Functions commit step.

resource "aws_dynamodb_table" "state" {
  name         = "qbo-ingest-state-${var.env}"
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

# -- Athena ------------------------------------------------------------------------------

resource "aws_athena_workgroup" "finance" {
  name          = "dkc-finance-${var.env}"
  force_destroy = true

  configuration {
    enforce_workgroup_configuration    = true
    publish_cloudwatch_metrics_enabled = true
    bytes_scanned_cutoff_per_query     = 1073741824 # 1 GB: a runaway Excel refresh cannot cost money

    engine_version {
      selected_engine_version = "Athena engine version 3"
    }

    result_configuration {
      output_location = "s3://${local.lake_bucket}/athena-results/"
      encryption_configuration {
        encryption_option = "SSE_S3"
      }
    }
  }
}
