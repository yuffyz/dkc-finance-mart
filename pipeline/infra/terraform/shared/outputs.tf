output "refresh_token_secret_arn" {
  value = aws_secretsmanager_secret.refresh_token.arn
}

output "refresh_token_secret_name" {
  value = aws_secretsmanager_secret.refresh_token.name
}

output "client_secret_arn" {
  value = aws_secretsmanager_secret.client.arn
}

output "client_secret_name" {
  value = aws_secretsmanager_secret.client.name
}

output "lease_table_name" {
  value = aws_dynamodb_table.api_lease.name
}

output "lease_table_arn" {
  value = aws_dynamodb_table.api_lease.arn
}

output "artifacts_bucket" {
  value = aws_s3_bucket.artifacts.bucket
}

output "aspire_client_secret_arn" {
  value = aws_secretsmanager_secret.aspire_client.arn
}

output "aspire_client_secret_name" {
  value = aws_secretsmanager_secret.aspire_client.name
}
