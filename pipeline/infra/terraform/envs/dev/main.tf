# QBO ingestion: dev. Dev runs on demand only (schedule disabled) so it rarely competes with prod for the shared token lease.
# Applied by GitHub Actions (deploy.yml) with role gha-qbo-deploy-dev.

terraform {
  required_version = ">= 1.10"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }
  backend "s3" {
    bucket       = "dkc-tfstate-429870640818"
    key          = "qbo/dev.tfstate"
    region       = "us-east-2"
    encrypt      = true
    use_lockfile = true
  }
}

provider "aws" {
  region              = var.region
  allowed_account_ids = [var.account_id]
  default_tags {
    tags = { project = "dkc-finance-mart", env = "dev", managed_by = "terraform" }
  }
}

data "terraform_remote_state" "shared" {
  backend = "s3"
  config = {
    bucket = "dkc-tfstate-429870640818"
    key    = "qbo/shared.tfstate"
    region = "us-east-2"
  }
}

module "pipeline" {
  source = "../../../../qbo/terraform"

  env              = "dev"
  account_id       = var.account_id
  region           = var.region
  db_prefix        = "dev_"
  schedule_enabled = false
  alert_emails     = var.alert_emails

  artifact_sha     = var.artifact_sha
  wheel_name       = var.wheel_name
  artifacts_bucket = data.terraform_remote_state.shared.outputs.artifacts_bucket

  refresh_token_secret_arn = data.terraform_remote_state.shared.outputs.refresh_token_secret_arn
  client_secret_arn        = data.terraform_remote_state.shared.outputs.client_secret_arn
  client_secret_name       = data.terraform_remote_state.shared.outputs.client_secret_name
  lease_table_name         = data.terraform_remote_state.shared.outputs.lease_table_name
  lease_table_arn          = data.terraform_remote_state.shared.outputs.lease_table_arn
}

module "aspire" {
  source = "../../../../aspire/terraform"

  env              = "dev"
  account_id       = var.account_id
  region           = var.region
  db_prefix        = "dev_"
  schedule_enabled = false
  alert_emails     = var.alert_emails

  lake_bucket      = module.pipeline.lake_bucket
  artifact_sha     = var.artifact_sha
  wheel_name       = var.wheel_name
  artifacts_bucket = data.terraform_remote_state.shared.outputs.artifacts_bucket

  client_secret_arn  = data.terraform_remote_state.shared.outputs.aspire_client_secret_arn
  client_secret_name = data.terraform_remote_state.shared.outputs.aspire_client_secret_name
}

output "state_machine_arn" {
  value = module.pipeline.state_machine_arn
}

output "reports_state_machine_arn" {
  value = module.pipeline.reports_state_machine_arn
}

output "lake_bucket" {
  value = module.pipeline.lake_bucket
}

output "databases" {
  value = module.pipeline.databases
}

output "athena_workgroup" {
  value = module.pipeline.athena_workgroup
}

output "aspire_state_machine_arn" {
  value = module.aspire.state_machine_arn
}

output "aspire_databases" {
  value = module.aspire.databases
}
