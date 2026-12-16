variable "account_id" {
  description = "DKC AWS account. allowed_account_ids stops a wrong profile from applying elsewhere."
  type        = string
  default     = "429870640818"
}

variable "region" {
  description = "us-east-1 is blocked in this account; everything lives in us-east-2."
  type        = string
  default     = "us-east-2"
}

variable "github_repo" {
  description = "owner/name of the repo allowed to assume the GitHub Actions roles."
  type        = string
  default     = "yuffyz/dkc-finance-mart"
}

variable "github_immutable_sub_prefix" {
  description = "Immutable OIDC subject prefix GitHub uses for this repo (sub_claim_prefix from the oidc/customization/sub API). Empty to trust only the classic form."
  type        = string
  default     = "repo:yuffyz@27201329/dkc-finance-mart@1331307358"
}
