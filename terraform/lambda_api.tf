locals {
  lambda_api_enabled = var.lambda_api_bootstrap_artifact_key != ""

  lambda_artifact_bucket = "webbpulse-lambda-artifacts-${data.aws_caller_identity.current.account_id}-${var.aws_region}"

  lambda_api_role_arn    = "arn:aws:iam::${data.aws_caller_identity.current.account_id}:role/${local.prefix}-api"
  lambda_worker_role_arn = "arn:aws:iam::${data.aws_caller_identity.current.account_id}:role/${local.prefix}-worker"

  lambda_api_worker_aliases = [
    "run-confirmations",
    "run-task-failures",
    "vcs-ingest",
    "github-webhooks",
    "workspace-cleanup",
    "aws-connect",
    "run-notifications",
    "vcs-run-reports",
    "registry-ingest",
  ]

  lambda_api_write_tables = sort(distinct(flatten([
    for domain in values(local.lambda_domains_declared) : concat(domain.tables, domain.read_tables)
  ])))

  lambda_api_write_arns = flatten([
    for table in local.lambda_api_write_tables : [
      module.dynamodb.table_arns[table],
      "${module.dynamodb.table_arns[table]}/index/*",
    ]
  ])

  lambda_api_domain_statements_by_sid = {
    for statement in flatten([
      for domain in sort(keys(local.lambda_domain_extra_statements)) : local.lambda_domain_extra_statements[domain]
    ]) : statement.Sid => statement...
  }

  lambda_api_domain_statements = [
    for sid in sort(keys(local.lambda_api_domain_statements_by_sid)) : local.lambda_api_domain_statements_by_sid[sid][0]
    if !startswith(sid, "ArtifactsBucket") && !startswith(sid, "StateBucket")
  ]

  lambda_api_consume_queue_arns = [
    module.run_confirmations.queue_arn,
    module.run_task_failures.queue_arn,
    module.vcs_ingest.queue_arn,
    module.github_webhooks.queue_arn,
    module.workspace_cleanup.queue_arn,
    module.aws_connect.queue_arn,
    module.run_notifications.queue_arn,
    module.registry_ingest.queue_arn,
  ]

  lambda_api_policies = {
    tables = jsonencode({
      Version = "2012-10-17"
      Statement = [
        {
          Sid      = "ReadWriteAppTables"
          Effect   = "Allow"
          Action   = local.dynamodb_write_actions
          Resource = local.lambda_api_write_arns
        },
      ]
    })
    buckets = jsonencode({
      Version   = "2012-10-17"
      Statement = concat(local.bucket_statements["State"], local.bucket_statements["Artifacts"])
    })
    domains = jsonencode({
      Version = "2012-10-17"
      Statement = concat(local.lambda_api_domain_statements, local.access_gate_enabled ? [
        {
          Sid      = "DecryptTheGateHeaderParameter"
          Effect   = "Allow"
          Action   = ["kms:Decrypt"]
          Resource = [data.aws_kms_alias.ssm.target_key_arn]
          Condition = {
            StringEquals = { "kms:ViaService" = ["ssm.${var.aws_region}.amazonaws.com"] }
          }
        },
      ] : [])
    })
    identity-tables  = module.identity.table_policy_json
    identity-signing = module.identity.signing_policy_json
  }

  lambda_worker_policies = {
    consume = jsonencode({
      Version = "2012-10-17"
      Statement = [
        {
          Sid      = "ConsumeAppQueues"
          Effect   = "Allow"
          Action   = ["sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:GetQueueAttributes"]
          Resource = local.lambda_api_consume_queue_arns
        },
        {
          Sid      = "ReadTheRunsStream"
          Effect   = "Allow"
          Action   = ["dynamodb:DescribeStream", "dynamodb:GetRecords", "dynamodb:GetShardIterator", "dynamodb:ListStreams"]
          Resource = [module.dynamodb.stream_arns["runs"]]
        },
      ]
    })
  }
}

resource "aws_iam_policy" "lambda_api" {
  for_each = local.lambda_api_enabled ? local.lambda_api_policies : {}

  name        = "${local.prefix}-app-${each.key}"
  description = "App-owned ${each.key} grants shared by the ${local.prefix} -api and -worker functions"
  policy      = each.value
}

resource "aws_iam_policy" "lambda_worker" {
  for_each = local.lambda_api_enabled ? local.lambda_worker_policies : {}

  name        = "${local.prefix}-worker-${each.key}"
  description = "App-owned ${each.key} grants of the ${local.prefix} -worker function"
  policy      = each.value
}

module "lambda_api" {
  count = local.lambda_api_enabled ? 1 : 0

  source  = "terraform.webbpulse.com/WebbPulse/platform-modules/aws//modules/lambda-api"
  version = "~> 2.46"

  name = local.prefix

  code_delivery = "ci"

  artifact = {
    s3_bucket = local.lambda_artifact_bucket
    s3_key    = var.lambda_api_bootstrap_artifact_key
  }

  handler     = "run.sh"
  memory_size = 1024
  timeout     = 29
  description = "The ${local.prefix} HTTP API, Root A behind the Lambda Web Adapter"

  environment_variables = local.lambda_domain_environment["api"]

  workers = {
    worker = {
      handler               = "app.worker.handler.handler"
      timeout               = local.registry_timeout
      description           = "The ${local.prefix} queue and stream consumer, dispatching by the alias it was invoked through"
      environment_variables = { SERVICE_NAME = "${local.project}-worker" }
      extra_aliases         = local.lambda_api_worker_aliases
    }
  }

  api_role = {
    additional_policy_arns = { for key, policy in aws_iam_policy.lambda_api : key => policy.arn }
    secret_arns            = [module.app_secrets.arns["app"]]
  }

  worker_role = {
    additional_policy_arns = merge(
      { for key, policy in aws_iam_policy.lambda_api : key => policy.arn },
      { for key, policy in aws_iam_policy.lambda_worker : key => policy.arn },
    )
    secret_arns = [module.app_secrets.arns["app"]]
  }

  tracing_mode          = "Active"
  log_retention_days    = 14
  log_format            = "JSON"
  application_log_level = "INFO"
  system_log_level      = "INFO"

  warm_ping = false
}

resource "aws_iam_policy" "lambda_api_deploy" {
  count = local.lambda_api_enabled ? 1 : 0

  name        = "${local.prefix}-lambda-api-deploy"
  description = "Lets the deploy job publish the -api and -worker functions and move their aliases"
  policy      = module.lambda_api[0].deploy_policy_json
}

resource "aws_iam_role_policy_attachment" "lambda_api_deploy" {
  count = local.lambda_api_enabled ? 1 : 0

  role       = module.github_actions_role.role_name
  policy_arn = aws_iam_policy.lambda_api_deploy[0].arn
}

output "lambda_deploy_targets" {
  description = "Function name to the aliases the deploy job moves, as JSON, for the LAMBDA_DEPLOY_TARGETS environment variable. Empty until the -api and -worker functions exist, which keeps the zip deploy off until then"
  value       = local.lambda_api_enabled ? jsonencode(module.lambda_api[0].deploy_targets) : ""
}

output "lambda_api_function_names" {
  description = "The -api function and each worker's name, empty until lambda_api_bootstrap_artifact_key is set"
  value       = local.lambda_api_enabled ? merge({ api = module.lambda_api[0].function_name }, { for key, worker in module.lambda_api[0].workers : key => worker.function_name }) : {}
}

output "lambda_worker_alias_arns" {
  description = "Worker alias name to its ARN, live plus one alias per event source, the targets the event source mappings will invoke"
  value       = local.lambda_api_enabled ? merge({ live = module.lambda_api[0].workers["worker"].alias_arn }, module.lambda_api[0].workers["worker"].extra_alias_arns) : {}
}
