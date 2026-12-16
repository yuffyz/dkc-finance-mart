# Step Functions state machine, EventBridge Scheduler, alerts.

# -- alerts ------------------------------------------------------------------------

resource "aws_sns_topic" "alerts" {
  name = "qbo-ingest-alerts-${var.env}"
}

resource "aws_sns_topic_subscription" "email" {
  for_each  = toset(var.alert_emails)
  topic_arn = aws_sns_topic.alerts.arn
  protocol  = "email"
  endpoint  = each.value
}

# -- state machine ---------------------------------------------------------------------

resource "aws_cloudwatch_log_group" "sfn" {
  name              = "/aws/vendedlogs/states/qbo-ingest-${var.env}"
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
  name               = "qbo-sfn-${var.env}"
  assume_role_policy = data.aws_iam_policy_document.sfn_trust.json
}

data "aws_iam_policy_document" "sfn" {
  statement {
    sid       = "RunGlueJobs"
    actions   = ["glue:StartJobRun", "glue:GetJobRun", "glue:GetJobRuns", "glue:BatchStopJobRun"]
    resources = [aws_glue_job.extract.arn, aws_glue_job.merge.arn, aws_glue_job.quality.arn, aws_glue_job.reports.arn]
  }
  statement {
    sid       = "ReadManifest"
    actions   = ["s3:GetObject"]
    resources = ["${aws_s3_bucket.lake.arn}/bronze/qbo/_manifests/*"]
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
  name   = "qbo-sfn-${var.env}"
  role   = aws_iam_role.sfn.id
  policy = data.aws_iam_policy_document.sfn.json
}

resource "aws_sfn_state_machine" "ingest" {
  name     = "qbo-ingest-${var.env}"
  role_arn = aws_iam_role.sfn.arn
  definition = templatefile("${path.module}/state_machine.asl.json.tftpl", {
    env               = var.env
    extract_job       = aws_glue_job.extract.name
    merge_job         = aws_glue_job.merge.name
    quality_job       = aws_glue_job.quality.name
    lake_bucket       = aws_s3_bucket.lake.bucket
    state_table       = aws_dynamodb_table.state.name
    alerts_topic_arn  = aws_sns_topic.alerts.arn
    merge_concurrency = var.merge_concurrency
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
  name               = "qbo-scheduler-${var.env}"
  assume_role_policy = data.aws_iam_policy_document.scheduler_trust.json
}

data "aws_iam_policy_document" "scheduler" {
  statement {
    actions   = ["states:StartExecution"]
    resources = [aws_sfn_state_machine.ingest.arn, aws_sfn_state_machine.reports.arn]
  }
}

resource "aws_iam_role_policy" "scheduler" {
  name   = "qbo-scheduler-${var.env}"
  role   = aws_iam_role.scheduler.id
  policy = data.aws_iam_policy_document.scheduler.json
}

locals {
  schedules = {
    # Always mode "auto": entities with no state backfill, the rest go incremental.
    daily = {
      expression  = "cron(0 5 * * ? *)"
      description = "Daily incremental (first run backfills)"
      input       = { mode = "auto" }
    }
    weekly = {
      expression  = "cron(0 6 ? * SUN *)"
      description = "Weekly: incremental + ID sweep for deletes + Iceberg maintenance"
      input       = { mode = "auto", id_sweep = true }
    }
  }
}

resource "aws_scheduler_schedule" "ingest" {
  for_each                     = local.schedules
  name                         = "qbo-${each.key}-${var.env}"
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

# Failures caught inside the state machine already publish to SNS (NotifyFailure).
# This catches what the state machine cannot report itself: the 4-hour timeout.
resource "aws_cloudwatch_metric_alarm" "timed_out" {
  alarm_name          = "qbo-ingest-timedout-${var.env}"
  alarm_description   = "A QBO ingestion execution hit its 4-hour timeout. Nothing was committed."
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
  alarm_name          = "qbo-ingest-stale-${var.env}"
  alarm_description   = "No successful QBO ingestion in 26 hours: data in Excel is going stale. Check the scheduler and the QBO token (ReauthorizationRequired needs a human to run `authorize`)."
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
