output "state_machine_arn" {
  value = aws_sfn_state_machine.ingest.arn
}

output "databases" {
  value = {
    bronze = aws_glue_catalog_database.bronze.name
    silver = aws_glue_catalog_database.silver.name
  }
}

output "state_table" {
  value = aws_dynamodb_table.state.name
}

output "glue_jobs" {
  value = { for k, j in aws_glue_job.job : k => j.name }
}

output "alerts_topic_arn" {
  value = aws_sns_topic.alerts.arn
}
