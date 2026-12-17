# Bootstrap: applied ONCE, by hand, by an admin (see DEPLOYMENT.md).
#
#   - S3 bucket holding every other stack's Terraform state
#   - GitHub Actions OIDC provider (no long-lived AWS keys in GitHub)
#   - gha-qbo-plan            read-only, for PR plans
#   - gha-qbo-deploy-<env>    deploys one environment, scoped by resource names
#
# State starts local. After the first apply, uncomment backend.tf and run
# `terraform init -migrate-state` to move it into the bucket it just created.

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
    tags = { project = "dkc-finance-mart", stack = "bootstrap", managed_by = "terraform" }
  }
}

locals {
  state_bucket = "dkc-tfstate-${var.account_id}"
  # GitHub may sign the OIDC sub with either the classic "repo:owner/name" form
  # or the immutable "repo:owner@id/name@id" form (this repo uses the latter;
  # see `gh api repos/OWNER/REPO/actions/oidc/customization/sub`). Trust both.
  repo_subs = distinct(compact(["repo:${var.github_repo}", var.github_immutable_sub_prefix]))
  envs = {
    dev  = { db_prefix = "dev_", artifacts_write = true }
    prod = { db_prefix = "", artifacts_write = false }
  }
}

# -- Terraform state bucket ----------------------------------------------------

resource "aws_s3_bucket" "state" {
  bucket = local.state_bucket
  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_s3_bucket_versioning" "state" {
  bucket = aws_s3_bucket.state.id
  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "state" {
  bucket = aws_s3_bucket.state.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "aws:kms"
    }
    bucket_key_enabled = true
  }
}

resource "aws_s3_bucket_public_access_block" "state" {
  bucket                  = aws_s3_bucket.state.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_lifecycle_configuration" "state" {
  bucket = aws_s3_bucket.state.id
  rule {
    id     = "expire-old-state-versions"
    status = "Enabled"
    filter {}
    noncurrent_version_expiration {
      noncurrent_days = 90
    }
  }
}

data "aws_iam_policy_document" "state_tls_only" {
  statement {
    sid       = "DenyInsecureTransport"
    effect    = "Deny"
    actions   = ["s3:*"]
    resources = [aws_s3_bucket.state.arn, "${aws_s3_bucket.state.arn}/*"]
    principals {
      type        = "*"
      identifiers = ["*"]
    }
    condition {
      test     = "Bool"
      variable = "aws:SecureTransport"
      values   = ["false"]
    }
  }
}

resource "aws_s3_bucket_policy" "state" {
  bucket = aws_s3_bucket.state.id
  policy = data.aws_iam_policy_document.state_tls_only.json
}

# -- GitHub OIDC ------------------------------------------------------------------

resource "aws_iam_openid_connect_provider" "github" {
  url            = "https://token.actions.githubusercontent.com"
  client_id_list = ["sts.amazonaws.com"]
}

data "aws_iam_policy_document" "trust_plan" {
  statement {
    actions = ["sts:AssumeRoleWithWebIdentity"]
    principals {
      type        = "Federated"
      identifiers = [aws_iam_openid_connect_provider.github.arn]
    }
    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:aud"
      values   = ["sts.amazonaws.com"]
    }
    condition {
      test     = "StringLike"
      variable = "token.actions.githubusercontent.com:sub"
      values   = [for s in local.repo_subs : "${s}:*"]
    }
  }
}

resource "aws_iam_role" "plan" {
  name                 = "gha-qbo-plan"
  assume_role_policy   = data.aws_iam_policy_document.trust_plan.json
  max_session_duration = 3600
}

resource "aws_iam_role_policy_attachment" "plan_readonly" {
  role       = aws_iam_role.plan.name
  policy_arn = "arn:aws:iam::aws:policy/ReadOnlyAccess"
}

data "aws_iam_policy_document" "plan_state" {
  statement {
    sid       = "ReadState"
    actions   = ["s3:GetObject", "s3:ListBucket"]
    resources = [aws_s3_bucket.state.arn, "${aws_s3_bucket.state.arn}/*"]
  }
}

resource "aws_iam_role_policy" "plan_state" {
  name   = "terraform-state-read"
  role   = aws_iam_role.plan.id
  policy = data.aws_iam_policy_document.plan_state.json
}

# -- deploy roles, one per environment ------------------------------------------------

data "aws_iam_policy_document" "trust_deploy" {
  for_each = local.envs
  statement {
    actions = ["sts:AssumeRoleWithWebIdentity"]
    principals {
      type        = "Federated"
      identifiers = [aws_iam_openid_connect_provider.github.arn]
    }
    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:aud"
      values   = ["sts.amazonaws.com"]
    }
    # Only jobs running in the matching GitHub Environment. Restrict that
    # environment to the main branch in the repo settings (DEPLOYMENT.md).
    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:sub"
      values   = [for s in local.repo_subs : "${s}:environment:${each.key}"]
    }
  }
}

data "aws_iam_policy_document" "deploy" {
  for_each = local.envs

  statement {
    sid       = "StateObjects"
    actions   = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"]
    resources = ["${aws_s3_bucket.state.arn}/qbo/${each.key}.tfstate", "${aws_s3_bucket.state.arn}/qbo/${each.key}.tfstate.tflock"]
  }
  statement {
    sid       = "StateRead"
    actions   = ["s3:GetObject", "s3:ListBucket"]
    resources = [aws_s3_bucket.state.arn, "${aws_s3_bucket.state.arn}/qbo/shared.tfstate"]
  }
  statement {
    sid       = "Artifacts"
    actions   = each.value.artifacts_write ? ["s3:GetObject", "s3:PutObject", "s3:ListBucket"] : ["s3:GetObject", "s3:ListBucket"]
    resources = ["arn:aws:s3:::dkc-artifacts-${var.account_id}", "arn:aws:s3:::dkc-artifacts-${var.account_id}/qbo/*"]
  }
  statement {
    sid       = "LakeBucket"
    actions   = ["s3:*"]
    resources = ["arn:aws:s3:::dkc-lake-${each.key}-${var.account_id}", "arn:aws:s3:::dkc-lake-${each.key}-${var.account_id}/*"]
  }
  statement {
    sid = "GlueJobsAndCatalog"
    actions = [
      "glue:CreateJob", "glue:UpdateJob", "glue:DeleteJob", "glue:TagResource", "glue:UntagResource",
      "glue:CreateDatabase", "glue:UpdateDatabase", "glue:DeleteDatabase", "glue:DeleteTable",
      # Athena CREATE OR REPLACE VIEW writes the view into the catalog (gold layer).
      "glue:CreateTable", "glue:UpdateTable",
    ]
    resources = [
      "arn:aws:glue:${var.region}:${var.account_id}:catalog",
      "arn:aws:glue:${var.region}:${var.account_id}:job/qbo-*-${each.key}",
      "arn:aws:glue:${var.region}:${var.account_id}:job/aspire-*-${each.key}",
      "arn:aws:glue:${var.region}:${var.account_id}:database/${each.value.db_prefix}qbo_*",
      "arn:aws:glue:${var.region}:${var.account_id}:table/${each.value.db_prefix}qbo_*/*",
      "arn:aws:glue:${var.region}:${var.account_id}:database/${each.value.db_prefix}aspire_*",
      "arn:aws:glue:${var.region}:${var.account_id}:table/${each.value.db_prefix}aspire_*/*",
    ]
  }
  statement {
    sid = "IamRolesForThisEnv"
    actions = [
      "iam:CreateRole", "iam:DeleteRole", "iam:UpdateRole", "iam:UpdateAssumeRolePolicy", "iam:TagRole",
      "iam:UntagRole", "iam:PutRolePolicy", "iam:DeleteRolePolicy", "iam:AttachRolePolicy",
      "iam:DetachRolePolicy", "iam:PassRole",
    ]
    resources = ["arn:aws:iam::${var.account_id}:role/qbo-*-${each.key}", "arn:aws:iam::${var.account_id}:role/aspire-*-${each.key}"]
  }
  statement {
    sid     = "StateTable"
    actions = ["dynamodb:*"]
    resources = [
      "arn:aws:dynamodb:${var.region}:${var.account_id}:table/qbo-ingest-state-${each.key}",
      "arn:aws:dynamodb:${var.region}:${var.account_id}:table/aspire-ingest-state-${each.key}",
    ]
  }
  statement {
    sid     = "Orchestration"
    actions = ["states:*", "scheduler:*", "sns:*", "athena:*"]
    resources = [
      "arn:aws:states:${var.region}:${var.account_id}:stateMachine:qbo-*-${each.key}",
      "arn:aws:states:${var.region}:${var.account_id}:execution:qbo-*-${each.key}:*",
      "arn:aws:scheduler:${var.region}:${var.account_id}:schedule/default/qbo-*-${each.key}",
      "arn:aws:sns:${var.region}:${var.account_id}:qbo-ingest-alerts-${each.key}",
      "arn:aws:states:${var.region}:${var.account_id}:stateMachine:aspire-*-${each.key}",
      "arn:aws:states:${var.region}:${var.account_id}:execution:aspire-*-${each.key}:*",
      "arn:aws:scheduler:${var.region}:${var.account_id}:schedule/default/aspire-*-${each.key}",
      "arn:aws:sns:${var.region}:${var.account_id}:aspire-ingest-alerts-${each.key}",
      "arn:aws:athena:${var.region}:${var.account_id}:workgroup/dkc-finance-${each.key}",
    ]
  }
  statement {
    sid = "LogsAndAlarms"
    actions = [
      "logs:CreateLogGroup", "logs:DeleteLogGroup", "logs:PutRetentionPolicy", "logs:DeleteRetentionPolicy",
      "logs:TagResource", "logs:UntagResource", "logs:TagLogGroup", "logs:ListTagsForResource",
      "cloudwatch:PutMetricAlarm", "cloudwatch:DeleteAlarms", "cloudwatch:TagResource", "cloudwatch:UntagResource",
    ]
    resources = [
      "arn:aws:logs:${var.region}:${var.account_id}:log-group:/aws/vendedlogs/states/qbo-*-${each.key}*",
      "arn:aws:cloudwatch:${var.region}:${var.account_id}:alarm:qbo-*-${each.key}",
      "arn:aws:logs:${var.region}:${var.account_id}:log-group:/aws/vendedlogs/states/aspire-*-${each.key}*",
      "arn:aws:cloudwatch:${var.region}:${var.account_id}:alarm:aspire-*-${each.key}",
    ]
  }
}

resource "aws_iam_role" "deploy" {
  for_each             = local.envs
  name                 = "gha-qbo-deploy-${each.key}"
  assume_role_policy   = data.aws_iam_policy_document.trust_deploy[each.key].json
  max_session_duration = 3600
}

resource "aws_iam_role_policy_attachment" "deploy_readonly" {
  for_each   = local.envs
  role       = aws_iam_role.deploy[each.key].name
  policy_arn = "arn:aws:iam::aws:policy/ReadOnlyAccess"
}

resource "aws_iam_role_policy" "deploy" {
  for_each = local.envs
  name     = "qbo-deploy-${each.key}"
  role     = aws_iam_role.deploy[each.key].id
  policy   = data.aws_iam_policy_document.deploy[each.key].json
}
