locals {
  drift_detection_schedule = "rate(1 hour)"
}

resource "aws_cloudwatch_event_rule" "drift_detection" {
  count = local.lambda_api_consumers_enabled ? 1 : 0

  name                = "${local.prefix}-drift-detection"
  description         = "Invokes the worker's ${local.vcs_reconcile_alias} alias to start the drift checks that are due"
  schedule_expression = local.drift_detection_schedule

  tags = local.common_tags
}

resource "aws_cloudwatch_event_target" "drift_detection" {
  count = local.lambda_api_consumers_enabled ? 1 : 0

  rule      = aws_cloudwatch_event_rule.drift_detection[0].name
  target_id = "drift-detection"
  arn       = module.lambda_api[0].workers["worker"].extra_alias_arns[local.vcs_reconcile_alias]

  input = jsonencode({
    source        = "aws.events"
    "detail-type" = "drift-sweep"
  })
}

resource "aws_lambda_permission" "drift_detection" {
  count = local.lambda_api_consumers_enabled ? 1 : 0

  statement_id  = "AllowEventBridgeDriftDetection"
  action        = "lambda:InvokeFunction"
  function_name = module.lambda_api[0].workers["worker"].function_name
  qualifier     = local.vcs_reconcile_alias
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.drift_detection[0].arn
}

output "drift_detection_schedule_rule" {
  description = "The EventBridge rule that starts due drift checks, null until lambda_api_consumers_enabled is true"
  value       = local.lambda_api_consumers_enabled ? aws_cloudwatch_event_rule.drift_detection[0].name : null
}
