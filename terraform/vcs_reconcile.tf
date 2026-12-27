locals {
  vcs_reconcile_alias    = "vcs-run-reconcile"
  vcs_reconcile_schedule = "rate(10 minutes)"
}

resource "aws_cloudwatch_event_rule" "vcs_reconcile" {
  count = local.lambda_api_consumers_enabled ? 1 : 0

  name                = "${local.prefix}-${local.vcs_reconcile_alias}"
  description         = "Invokes the worker's ${local.vcs_reconcile_alias} alias to start runs stuck pending and report VCS runs whose terminal status never reached GitHub"
  schedule_expression = local.vcs_reconcile_schedule

  tags = local.common_tags
}

resource "aws_cloudwatch_event_target" "vcs_reconcile" {
  count = local.lambda_api_consumers_enabled ? 1 : 0

  rule      = aws_cloudwatch_event_rule.vcs_reconcile[0].name
  target_id = local.vcs_reconcile_alias
  arn       = module.lambda_api[0].workers["worker"].extra_alias_arns[local.vcs_reconcile_alias]
}

resource "aws_lambda_permission" "vcs_reconcile" {
  count = local.lambda_api_consumers_enabled ? 1 : 0

  statement_id  = "AllowEventBridgeVcsRunReconcile"
  action        = "lambda:InvokeFunction"
  function_name = module.lambda_api[0].workers["worker"].function_name
  qualifier     = local.vcs_reconcile_alias
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.vcs_reconcile[0].arn
}

output "vcs_reconcile_schedule_rule" {
  description = "The EventBridge rule that runs the VCS reconcile sweep, null until lambda_api_consumers_enabled is true"
  value       = local.lambda_api_consumers_enabled ? aws_cloudwatch_event_rule.vcs_reconcile[0].name : null
}
