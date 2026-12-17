# Shared by dev and prod (one AWS account, one production QBO token).
#
#   qbo/dkc/refresh_token   the ONE production refresh token. Dev, prod and the
#                           laptop CLI all read and write it. Never copied.
#   qbo/dkc/client          {"client_id": "...", "client_secret": "..."}
#   aspire/dkc/client       {"client_id": "...", "secret": "..."}  Aspire API keys (dev and prod)
#   qbo-api-lease           one holder of the token at a time
#   dkc-artifacts-<acct>    wheels, Glue scripts and config, keyed by git SHA
#
# Secret VALUES are never in Terraform. Set them out of band (DEPLOYMENT.md).
# Applied by an admin; changes here are rare and deliberate.

terraform {
  required_version = ">= 1.10"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }
}

provider "aws" {
  region              = var.region
  allowed_account_ids = [var.account_id]
  default_tags {
    tags = { project = "dkc-finance-mart", stack = "shared", managed_by = "terraform" }
  }
}

resource "aws_secretsmanager_secret" "refresh_token" {
  name                    = "qbo/dkc/refresh_token"
  description             = "QBO production OAuth refresh token (realm 123146065192254). Rotated by Intuit; written back by TokenManager. Shared by dev, prod and the laptop CLI."
  recovery_window_in_days = 7
  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_secretsmanager_secret" "client" {
  name                    = "qbo/dkc/client"
  description             = "Intuit Production app keys as JSON: {\"client_id\": ..., \"client_secret\": ...}"
  recovery_window_in_days = 7
}

resource "aws_secretsmanager_secret" "aspire_client" {
  name                    = "aspire/dkc/client"
  description             = "Aspire Cloud API keys as JSON: {\"client_id\": ..., \"secret\": ...}. Read by the aspire-extract jobs."
  recovery_window_in_days = 7
}

resource "aws_dynamodb_table" "api_lease" {
  name         = "qbo-api-lease"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "lease"

  attribute {
    name = "lease"
    type = "S"
  }

  # Housekeeping only: the lease logic checks expires_at itself, because TTL
  # deletion can lag by hours.
  ttl {
    attribute_name = "expires_at"
    enabled        = true
  }
}

resource "aws_s3_bucket" "artifacts" {
  bucket = "dkc-artifacts-${var.account_id}"
}

resource "aws_s3_bucket_versioning" "artifacts" {
  bucket = aws_s3_bucket.artifacts.id
  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "artifacts" {
  bucket = aws_s3_bucket.artifacts.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "aws:kms"
    }
    bucket_key_enabled = true
  }
}

resource "aws_s3_bucket_public_access_block" "artifacts" {
  bucket                  = aws_s3_bucket.artifacts.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_lifecycle_configuration" "artifacts" {
  bucket = aws_s3_bucket.artifacts.id
  rule {
    # Old SHAs are what a rollback re-applies; keep six months of them.
    id     = "expire-old-builds"
    status = "Enabled"
    filter {
      prefix = "qbo/"
    }
    expiration {
      days = 180
    }
    noncurrent_version_expiration {
      noncurrent_days = 30
    }
  }
}
