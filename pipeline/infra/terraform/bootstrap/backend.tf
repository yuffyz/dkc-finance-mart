# Uncomment AFTER the first apply has created the bucket, then run:
#   terraform init -migrate-state
#
# terraform {
#   backend "s3" {
#     bucket       = "dkc-tfstate-429870640818"
#     key          = "qbo/bootstrap.tfstate"
#     region       = "us-east-2"
#     encrypt      = true
#     use_lockfile = true
#   }
# }
