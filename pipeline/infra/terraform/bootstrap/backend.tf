# State lives in the bucket this stack creates (migrated after the first apply).
terraform {
  backend "s3" {
    bucket       = "dkc-tfstate-429870640818"
    key          = "qbo/bootstrap.tfstate"
    region       = "us-east-2"
    encrypt      = true
    use_lockfile = true
  }
}
