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
  description = "Glue database names are account-wide: prod uses qbo_*, dev uses dev_qbo_*."
  type        = string
}

variable "artifacts_bucket" {
  type = string
}

variable "artifact_sha" {
  description = "Git SHA whose build (wheel, scripts, config) the jobs run. Immutable; rollback = previous SHA."
  type        = string
}

variable "wheel_name" {
  description = "Wheel file name under qbo/<sha>/dist/ (pip needs the real name)."
  type        = string
  default     = "dkc_finance_mart-0.1.0-py3-none-any.whl"
}

variable "refresh_token_secret_arn" {
  type = string
}

variable "client_secret_arn" {
  type = string
}

variable "client_secret_name" {
  type = string
}

variable "lease_table_name" {
  type = string
}

variable "lease_table_arn" {
  type = string
}

variable "schedule_enabled" {
  description = "Off in dev: dev runs on demand so it rarely competes with prod for the token lease."
  type        = bool
}

variable "alert_emails" {
  description = "Subscribed to failure alerts. Each address must confirm the SNS email."
  type        = list(string)
  default     = []
}

variable "glue_version" {
  type    = string
  default = "5.0"
}

variable "merge_concurrency" {
  description = "Parallel merge jobs per execution (Map MaxConcurrency)."
  type        = number
  default     = 4
}

variable "bronze_retention_days" {
  type    = number
  default = 400
}
