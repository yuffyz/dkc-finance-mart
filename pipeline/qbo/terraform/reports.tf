# Daily QBO report snapshots (TrialBalance, BalanceSheet, P&L, aging, GL, ...).
#
# Separate from the entity pipeline on purpose: a report failure must not
# block entity watermarks, and the entity pipeline must not wait on reports.
# Both share the API lease, so they never call QBO at the same time.
#
#   scheduler (07:00 NY) -> qbo-reports-<env> state machine -> qbo-reports-<env> Glue job
#                                                     \-> SNS on failure

resource "aws_glue_job" "reports" {
  name              = "qbo-reports-${var.env}"
  description       = "QBO report endpoints -> bronze JSON + qbo_silver.rpt_* snapshot tables (one snapshot_date per run)."
  role_arn          = aws_iam_role.glue.arn
  glue_version      = var.glue_version
  worker_type       = "G.1X"
  number_of_workers = 2
  timeout           = 60
  max_retries       = 0

  command {
    name            = "glueetl"
    python_version  = "3"
    script_location = "${local.artifact_base}/glue/jobs/qbo_reports.py"
  }

  execution_property {
    max_concurrent_runs = 2
  }

  default_arguments = merge(local.glue_common_args, {
    "--reports_file"     = "${local.artifact_base}/config/qbo_reports.yml"
    "--accounts_file"    = "${local.artifact_base}/config/accounts.yml"
    "--lease_table"      = var.lease_table_name
    "--client_secret_id" = var.client_secret_name
    "--silver_db"        = local.silver_db
    "--gold_db"          = local.gold_db
    "--athena_workgroup" = aws_athena_workgroup.finance.name
    "--warehouse"        = local.warehouse
    "--as_of"            = "yesterday"
    "--reports"          = "[]"
  })
}

resource "aws_sfn_state_machine" "reports" {
  name     = "qbo-reports-${var.env}"
  role_arn = aws_iam_role.sfn.arn
  definition = jsonencode({
    Comment        = "QBO report snapshots (${var.env}). Input: {\"as_of\": \"yesterday\"|\"YYYY-MM-DD\", \"reports\": [] | [\"BalanceSheet\", ...]}"
    TimeoutSeconds = 7200
    StartAt        = "Defaults"
    States = {
      Defaults = {
        Type       = "Pass"
        Result     = { as_of = "yesterday", reports = [] }
        ResultPath = "$.defaults"
        Next       = "InitRun"
      }
      InitRun = {
        Type = "Pass"
        Parameters = {
          "args.$"   = "States.JsonMerge($.defaults, $$.Execution.Input, false)"
          "run_id.$" = "$$.Execution.Name"
        }
        Next = "Snapshot"
      }
      Snapshot = {
        Type     = "Task"
        Comment  = "Waits up to 30 min for the shared API lease (the 05:00 entity run normally holds it for a few minutes)."
        Resource = "arn:aws:states:::glue:startJobRun.sync"
        Parameters = {
          JobName = aws_glue_job.reports.name
          Arguments = {
            "--run_id.$"  = "$.run_id"
            "--as_of.$"   = "$.args.as_of"
            "--reports.$" = "States.JsonToString($.args.reports)"
          }
        }
        ResultPath = null
        Retry = [
          { ErrorEquals = ["Glue.ConcurrentRunsExceededException"], IntervalSeconds = 120, MaxAttempts = 5, BackoffRate = 1.5 },
          { ErrorEquals = ["States.TaskFailed"], IntervalSeconds = 300, MaxAttempts = 1 },
        ]
        Catch = [{ ErrorEquals = ["States.ALL"], ResultPath = "$.error", Next = "NotifyFailure" }]
        Next  = "Done"
      }
      Done = { Type = "Succeed" }
      NotifyFailure = {
        Type     = "Task"
        Resource = "arn:aws:states:::sns:publish"
        Parameters = {
          TopicArn    = aws_sns_topic.alerts.arn
          Subject     = "QBO report snapshot failed (${var.env})"
          "Message.$" = "States.Format('Execution {} failed. A report tie-out failure writes nothing; a TB tie failure (gold.tb_tie_check) is raised after the snapshot is written. Rerun with the same as_of once fixed. Error: {}', $$.Execution.Id, States.JsonToString($.error))"
        }
        ResultPath = null
        Next       = "Failed"
      }
      Failed = { Type = "Fail", Error = "QboReportsFailed", Cause = "See the NotifyFailure input and the Glue job logs." }
    }
  })

  logging_configuration {
    log_destination        = "${aws_cloudwatch_log_group.sfn_reports.arn}:*"
    include_execution_data = false
    level                  = "ERROR"
  }

  tracing_configuration {
    enabled = true
  }

  depends_on = [aws_iam_role_policy.sfn]
}

resource "aws_cloudwatch_log_group" "sfn_reports" {
  name              = "/aws/vendedlogs/states/qbo-reports-${var.env}"
  retention_in_days = 30
}

resource "aws_scheduler_schedule" "reports" {
  name                         = "qbo-reports-daily-${var.env}"
  description                  = "Daily QBO report snapshots as of yesterday"
  schedule_expression          = "cron(0 7 * * ? *)"
  schedule_expression_timezone = "America/New_York"
  state                        = var.schedule_enabled ? "ENABLED" : "DISABLED"

  flexible_time_window {
    mode = "OFF"
  }

  target {
    arn      = aws_sfn_state_machine.reports.arn
    role_arn = aws_iam_role.scheduler.arn
    input    = jsonencode({ as_of = "yesterday" })
    retry_policy {
      maximum_retry_attempts = 0
    }
  }
}

resource "aws_cloudwatch_metric_alarm" "reports_stale" {
  count               = var.schedule_enabled ? 1 : 0
  alarm_name          = "qbo-reports-stale-${var.env}"
  alarm_description   = "No successful QBO report snapshot in 26 hours."
  namespace           = "AWS/States"
  metric_name         = "ExecutionsSucceeded"
  dimensions          = { StateMachineArn = aws_sfn_state_machine.reports.arn }
  statistic           = "Sum"
  period              = 3600
  evaluation_periods  = 26
  threshold           = 1
  comparison_operator = "LessThanThreshold"
  treat_missing_data  = "breaching"
  alarm_actions       = [aws_sns_topic.alerts.arn]
  ok_actions          = [aws_sns_topic.alerts.arn]
}
