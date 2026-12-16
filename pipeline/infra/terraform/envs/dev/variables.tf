variable "account_id" {
  type    = string
  default = "429870640818"
}

variable "region" {
  type    = string
  default = "us-east-2"
}

variable "artifact_sha" {
  description = "Git SHA of the build to run (CI passes github.sha). Rollback = apply an older SHA."
  type        = string
}

variable "wheel_name" {
  type    = string
  default = "dkc_finance_mart-0.1.0-py3-none-any.whl"
}

variable "alert_emails" {
  description = "Failure alert recipients. Set in terraform.tfvars or the ALERT_EMAILS repo variable."
  type        = list(string)
  default     = []
}
