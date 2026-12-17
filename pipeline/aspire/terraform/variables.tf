variable "env" {
  description = "dev | prod. Suffixes every resource name."
  type        = string
  validation {
    condition     = contains(["dev", "prod"], var.env)
    error_message = "env must be dev or prod."
  }
}

variable "account_id" {
  type = string
}

variable "region" {
  type = string
}

variable "db_prefix" {
  description = "Glue database names are account-wide: prod uses aspire_*, dev uses dev_aspire_*."
  type        = string
}

variable "lake_bucket" {
  description = "The environment's lake bucket (created by the QBO module). Aspire writes under bronze/aspire/ and warehouse/."
  type        = string
}

variable "artifacts_bucket" {
  type = string
}

variable "artifact_sha" {
  description = "Git SHA whose build (wheel, scripts, config) the jobs run. Same build as the QBO jobs."
  type        = string
}

variable "wheel_name" {
  type    = string
  default = "dkc_finance_mart-0.1.0-py3-none-any.whl"
}

variable "client_secret_arn" {
  description = "aspire/dkc/client (shared stack)."
  type        = string
}

variable "client_secret_name" {
  type = string
}

variable "schedule_enabled" {
  description = "Off in dev: dev runs on demand."
  type        = bool
}

variable "alert_emails" {
  type    = list(string)
  default = []
}

variable "glue_version" {
  type    = string
  default = "5.0"
}
