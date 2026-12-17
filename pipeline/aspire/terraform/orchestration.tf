# Step Functions state machine, EventBridge Scheduler, alerts.

resource "aws_sns_topic" "alerts" {
  name = "aspire-ingest-alerts-${var.env}"
}

resource "aws_sns_topic_subscription" "email" {
  for_each  = toset(var.alert_emails)
  topic_arn = aws_sns_topic.alerts.arn
  protocol  = "email"
  endpoint  = each.value
}

resource "aws_cloudwatch_log_group" "sfn" {
  name              = "/aws/vendedlogs/states/aspire-ingest-${var.env}"
  retention_in_days = 30
}

data "aws_iam_policy_document" "sfn_trust" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["states.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [var.account_id]
    }
  }
}

resource "aws_iam_role" "sfn" {
  name               = "aspire-sfn-${var.env}"
  assume_role_policy = data.aws_iam_policy_document.sfn_trust.json
}

data "aws_iam_policy_document" "sfn" {
  statement {
    sid       = "RunGlueJobs"
    actions   = ["glue:StartJobRun", "glue:GetJobRun", "glue:GetJobRuns", "glue:BatchStopJobRun"]
    resources = [for j in aws_glue_job.job : j.arn]
  }
  statement {
    sid       = "ReadManifest"
    actions   = ["s3:GetObject"]
    resources = ["${local.lake_arn}/bronze/aspire/_manifests/*"]
  }
  statement {
    sid       = "CommitWatermarks"
    actions   = ["dynamodb:UpdateItem"]
    resources = [aws_dynamodb_table.state.arn]
  }
  statement {
    sid       = "Alert"
    actions   = ["sns:Publish"]
    resources = [aws_sns_topic.alerts.arn]
  }
  statement {
    sid = "Logging"
    actions = [
      "logs:CreateLogDelivery", "logs:GetLogDelivery", "logs:UpdateLogDelivery", "logs:DeleteLogDelivery",
      "logs:ListLogDeliveries", "logs:PutResourcePolicy", "logs:DescribeResourcePolicies", "logs:DescribeLogGroups",
      "xray:PutTraceSegments", "xray:PutTelemetryRecords", "xray:GetSamplingRules", "xray:GetSamplingTargets",
    ]
    resources = ["*"]
  }
}

resource "aws_iam_role_policy" "sfn" {
  name   = "aspire-sfn-${var.env}"
  role   = aws_iam_role.sfn.id
  policy = data.aws_iam_policy_document.sfn.json
}

resource "aws_sfn_state_machine" "ingest" {
  name     = "aspire-ingest-${var.env}"
  role_arn = aws_iam_role.sfn.arn
  definition = templatefile("${path.module}/state_machine.asl.json.tftpl", {
    env              = var.env
    extract_job      = aws_glue_job.job["extract"].name
    merge_job        = aws_glue_job.job["merge"].name
    quality_job      = aws_glue_job.job["quality"].name
    lake_bucket      = var.lake_bucket
    state_table      = aws_dynamodb_table.state.name
    alerts_topic_arn = aws_sns_topic.alerts.arn
  })

  logging_configuration {
    log_destination        = "${aws_cloudwatch_log_group.sfn.arn}:*"
    include_execution_data = false
    level                  = "ERROR"
  }

  tracing_configuration {
    enabled = true
  }

  depends_on = [aws_iam_role_policy.sfn]
}

# -- schedules -------------------------------------------------------------------------

data "aws_iam_policy_document" "scheduler_trust" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["scheduler.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [var.account_id]
    }
  }
}

resource "aws_iam_role" "scheduler" {
  name               = "aspire-scheduler-${var.env}"
  assume_role_policy = data.aws_iam_policy_document.scheduler_trust.json
}

data "aws_iam_policy_document" "scheduler" {
  statement {
    actions   = ["states:StartExecution"]
    resources = [aws_sfn_state_machine.ingest.arn]
  }
}

resource "aws_iam_role_policy" "scheduler" {
  name   = "aspire-scheduler-${var.env}"
  role   = aws_iam_role.scheduler.id
  policy = data.aws_iam_policy_document.scheduler.json
}

locals {
  schedules = {
    # Aspire needs no API lease, so it can overlap the QBO runs; 05:30 keeps the
    # morning's data fresh before the 07:00 QBO report snapshots.
    daily = {
      expression  = "cron(30 5 ? * MON-SAT *)"
      description = "Daily incremental (first run backfills); every run also snapshots live keys for deletes"
      input       = { mode = "auto" }
    }
    weekly = {
      expression  = "cron(30 5 ? * SUN *)"
      description = "Weekly: incremental + Iceberg maintenance"
      input       = { mode = "auto", maintenance = true }
    }
  }
}

resource "aws_scheduler_schedule" "ingest" {
  for_each                     = local.schedules
  name                         = "aspire-${each.key}-${var.env}"
  description                  = each.value.description
  schedule_expression          = each.value.expression
  schedule_expression_timezone = "America/New_York"
  state                        = var.schedule_enabled ? "ENABLED" : "DISABLED"

  flexible_time_window {
    mode = "OFF"
  }

  target {
    arn      = aws_sfn_state_machine.ingest.arn
    role_arn = aws_iam_role.scheduler.arn
    input    = jsonencode(each.value.input)
    retry_policy {
      maximum_retry_attempts = 0
    }
  }
}

# -- alarms -----------------------------------------------------------------------------

resource "aws_cloudwatch_metric_alarm" "timed_out" {
  alarm_name          = "aspire-ingest-timedout-${var.env}"
  alarm_description   = "An Aspire ingestion execution hit its 6-hour timeout. Nothing was committed."
  namespace           = "AWS/States"
  metric_name         = "ExecutionsTimedOut"
  dimensions          = { StateMachineArn = aws_sfn_state_machine.ingest.arn }
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alerts.arn]
}

resource "aws_cloudwatch_metric_alarm" "stale" {
  count               = var.schedule_enabled ? 1 : 0
  alarm_name          = "aspire-ingest-stale-${var.env}"
  alarm_description   = "No successful Aspire ingestion in 26 hours. Check the scheduler and the aspire/dkc/client keys."
  namespace           = "AWS/States"
  metric_name         = "ExecutionsSucceeded"
  dimensions          = { StateMachineArn = aws_sfn_state_machine.ingest.arn }
  statistic           = "Sum"
  period              = 3600
  evaluation_periods  = 26
  threshold           = 1
  comparison_operator = "LessThanThreshold"
  treat_missing_data  = "breaching"
  alarm_actions       = [aws_sns_topic.alerts.arn]
  ok_actions          = [aws_sns_topic.alerts.arn]
}
