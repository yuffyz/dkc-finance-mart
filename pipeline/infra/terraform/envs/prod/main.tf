# QBO ingestion: prod. Prod runs daily at 05:00 and weekly (Sun 06:00, with ID sweep) America/New_York.
# Applied by GitHub Actions (deploy.yml) with role gha-qbo-deploy-prod.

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
    key          = "qbo/prod.tfstate"
    region       = "us-east-2"
    encrypt      = true
    use_lockfile = true
  }
}

provider "aws" {
  region              = var.region
  allowed_account_ids = [var.account_id]
  default_tags {
    tags = { project = "dkc-finance-mart", env = "prod", managed_by = "terraform" }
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
  source = "../../modules/qbo_pipeline"

  env              = "prod"
  account_id       = var.account_id
  region           = var.region
  db_prefix        = ""
  schedule_enabled = true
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
