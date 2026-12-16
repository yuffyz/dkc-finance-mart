terraform {
  backend "s3" {
    bucket       = "dkc-tfstate-429870640818"
    key          = "qbo/shared.tfstate"
    region       = "us-east-2"
    encrypt      = true
    use_lockfile = true
  }
}
