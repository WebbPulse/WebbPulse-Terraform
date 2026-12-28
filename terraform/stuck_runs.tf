locals {
  stuck_runs_alarm_enabled = local.production_alarms && local.lambda_api_consumers_enabled
  stuck_runs_metric        = "StuckPendingRuns"
  stuck_runs_event         = "runs.dispatch_sweep.stuck"
}

resource "aws_cloudwatch_log_metric_filter" "stuck_pending_runs" {
  count = local.stuck_runs_alarm_enabled ? 1 : 0

  name           = "${local.prefix}-stuck-pending-runs"
  log_group_name = module.lambda_api[0].workers["worker"].log_group_name
  pattern        = "{ $.event = \"${local.stuck_runs_event}\" }"

  metric_transformation {
    name      = local.stuck_runs_metric
    namespace = local.prefix
    value     = "1"
    unit      = "Count"
  }
}

resource "aws_cloudwatch_metric_alarm" "stuck_pending_runs" {
  count = local.stuck_runs_alarm_enabled ? 1 : 0

  alarm_name          = "${local.prefix}-stuck-pending-runs"
  alarm_description   = "The dispatch sweep found a run pending with nothing ahead of it. It restarts the run or fails it; the worker log's ${local.stuck_runs_event} events name the run and the outcome."
  namespace           = local.prefix
  metric_name         = aws_cloudwatch_log_metric_filter.stuck_pending_runs[0].metric_transformation[0].name
  statistic           = "Sum"
  period              = 600
  evaluation_periods  = 1
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [module.alarms.sns_topic_arn]
  tags                = local.common_tags
}
