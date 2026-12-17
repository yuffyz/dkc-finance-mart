output "state_machine_arn" {
  value = aws_sfn_state_machine.ingest.arn
}

output "reports_state_machine_arn" {
  value = aws_sfn_state_machine.reports.arn
}

output "lake_bucket" {
  value = aws_s3_bucket.lake.bucket
}

output "databases" {
  value = {
    bronze = aws_glue_catalog_database.bronze.name
    silver = aws_glue_catalog_database.silver.name
    gold   = aws_glue_catalog_database.gold.name
  }
}

output "state_table" {
  value = aws_dynamodb_table.state.name
}

output "glue_jobs" {
  value = {
    extract = aws_glue_job.extract.name
    merge   = aws_glue_job.merge.name
    quality = aws_glue_job.quality.name
    reports = aws_glue_job.reports.name
  }
}

output "athena_workgroup" {
  value = aws_athena_workgroup.finance.name
}

output "alerts_topic_arn" {
  value = aws_sns_topic.alerts.arn
}
