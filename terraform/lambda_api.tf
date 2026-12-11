locals {
  lambda_api_enabled = var.lambda_api_enabled

  lambda_api_artifact_name = "webbpulse-terraform-api"

  lambda_artifact_bucket = "webbpulse-lambda-artifacts-${data.aws_caller_identity.current.account_id}-${var.aws_region}"

  lambda_api_role_arn    = "arn:aws:iam::${data.aws_caller_identity.current.account_id}:role/${local.prefix}-api"
  lambda_worker_role_arn = "arn:aws:iam::${data.aws_caller_identity.current.account_id}:role/${local.prefix}-worker"

  lambda_api_consumers_enabled = local.lambda_api_enabled && var.lambda_api_consumers_enabled

  lambda_api_routes_enabled = local.lambda_api_enabled && var.lambda_api_routes_enabled

  lambda_domain_consumers_enabled = !local.lambda_api_consumers_enabled

  lambda_worker_timeout = local.registry_timeout

  lambda_api_worker_aliases = sort(keys(local.lambda_worker_event_sources))

  lambda_worker_queue_settings = {
    run-confirmations = { maximum_concurrency = 10, queue_visibility_timeout_seconds = local.lambda_domain_timeout * 6, minimum_visibility_multiplier = 1 }
    run-task-failures = { maximum_concurrency = 5, queue_visibility_timeout_seconds = local.lambda_domain_timeout * 6, minimum_visibility_multiplier = 1 }
    vcs-ingest        = { maximum_concurrency = 5, queue_visibility_timeout_seconds = local.lambda_domain_timeout * 6, minimum_visibility_multiplier = 1 }
    github-webhooks   = { maximum_concurrency = 10, queue_visibility_timeout_seconds = local.lambda_domain_timeout * 6, minimum_visibility_multiplier = 1 }
    workspace-cleanup = { maximum_concurrency = 2, queue_visibility_timeout_seconds = local.lambda_domain_timeout * 6, minimum_visibility_multiplier = 1 }
    aws-connect       = { maximum_concurrency = 2, queue_visibility_timeout_seconds = local.lambda_domain_timeout * 6, minimum_visibility_multiplier = 1 }
    run-notifications = { maximum_concurrency = 5, queue_visibility_timeout_seconds = local.lambda_domain_timeout * 6, minimum_visibility_multiplier = 1 }
    registry-ingest   = { maximum_concurrency = 2, queue_visibility_timeout_seconds = local.registry_timeout * 6, minimum_visibility_multiplier = 6 }
  }

  lambda_domain_queue_sources = merge(
    local.lambda_domains_declared["runs"].sqs_event_sources,
    local.lambda_domains_declared["registry"].sqs_event_sources,
  )

  lambda_worker_event_sources = merge(
    {
      for key, source in local.lambda_domain_queue_sources : replace(key, "_", "-") => {
        source_arn                         = source.queue_arn
        enabled                            = local.lambda_api_consumers_enabled
        batch_size                         = source.batch_size
        maximum_batching_window_in_seconds = source.maximum_batching_window_seconds
        maximum_concurrency                = local.lambda_worker_queue_settings[replace(key, "_", "-")].maximum_concurrency
        queue_visibility_timeout_seconds   = local.lambda_worker_queue_settings[replace(key, "_", "-")].queue_visibility_timeout_seconds
        minimum_visibility_multiplier      = local.lambda_worker_queue_settings[replace(key, "_", "-")].minimum_visibility_multiplier
        maximum_retry_attempts             = null
        filter_patterns                    = []
      }
    },
    {
      for key, source in local.lambda_domains_declared["runs"].stream_sources : replace(key, "_", "-") => {
        source_arn                         = source.stream_arn
        enabled                            = local.lambda_api_consumers_enabled
        batch_size                         = source.batch_size
        maximum_batching_window_in_seconds = source.maximum_batching_window_in_seconds
        maximum_concurrency                = null
        queue_visibility_timeout_seconds   = null
        minimum_visibility_multiplier      = 6
        maximum_retry_attempts             = source.maximum_retry_attempts
        filter_patterns                    = source.filter_patterns
      }
    },
  )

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
      Version   = "2012-10-17"
      Statement = local.lambda_api_domain_statements
    })
  }

  lambda_api_kms_key_arns = local.access_gate_enabled ? [data.aws_kms_alias.ssm.target_key_arn] : []

  lambda_api_kms_via_services = local.access_gate_enabled ? ["ssm"] : null
}

resource "aws_iam_policy" "lambda_api" {
  for_each = local.lambda_api_enabled ? local.lambda_api_policies : {}

  name        = "${local.prefix}-app-${each.key}"
  description = "App-owned ${each.key} grants shared by the ${local.prefix} -api and -worker functions"
  policy      = each.value
}

module "lambda_api" {
  count = local.lambda_api_enabled ? 1 : 0

  source  = "terraform.webbpulse.com/WebbPulse/platform-modules/aws//modules/lambda-api"
  version = "~> 2.49"

  name = local.prefix

  code_delivery = "ci"

  artifact = {
    s3_bucket = local.lambda_artifact_bucket
    s3_key    = "lambda/${local.lambda_api_artifact_name}/bootstrap.zip"
  }

  handler     = "run.sh"
  memory_size = 1024
  timeout     = 29
  description = "The ${local.prefix} HTTP API, Root A behind the Lambda Web Adapter"

  environment_variables = local.lambda_domain_environment["api"]

  workers = {
    worker = {
      handler                 = "app.worker.handler.handler"
      timeout                 = local.lambda_worker_timeout
      description             = "The ${local.prefix} queue and stream consumer, dispatching by the alias it was invoked through"
      inherit_api_environment = true
      environment_variables   = { SERVICE_NAME = "${local.project}-worker" }
      extra_aliases           = concat(local.lambda_api_worker_aliases, [local.vcs_reconcile_alias])
    }
  }

  api_role = {
    additional_policy_arns = { for key, policy in aws_iam_policy.lambda_api : key => policy.arn }
    secret_arns            = [module.app_secrets.arns["app"]]
    kms_key_arns           = local.lambda_api_kms_key_arns
    kms_via_services       = local.lambda_api_kms_via_services
  }

  worker_role = {
    additional_policy_arns = { for key, policy in aws_iam_policy.lambda_api : key => policy.arn }
    secret_arns            = [module.app_secrets.arns["app"]]
    kms_key_arns           = local.lambda_api_kms_key_arns
    kms_via_services       = local.lambda_api_kms_via_services
  }

  tracing_mode          = "Active"
  log_retention_days    = 14
  log_format            = "JSON"
  application_log_level = "INFO"
  system_log_level      = "INFO"

  warm_ping = local.lambda_api_routes_enabled
}

module "lambda_worker_event_source" {
  for_each = local.lambda_api_enabled ? local.lambda_worker_event_sources : {}

  source  = "terraform.webbpulse.com/WebbPulse/platform-modules/aws//modules/lambda-event-source"
  version = "~> 2.49"

  function_name            = module.lambda_api[0].workers["worker"].extra_alias_arns[each.key]
  role_name                = module.lambda_api[0].worker_role_name
  function_timeout_seconds = local.lambda_worker_timeout

  event_sources = {
    (each.key) = each.value
  }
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

output "lambda_api_function_names" {
  description = "The -api function and each worker's name, empty until lambda_api_enabled is true"
  value       = local.lambda_api_enabled ? merge({ api = module.lambda_api[0].function_name }, { for key, worker in module.lambda_api[0].workers : key => worker.function_name }) : {}
}

output "lambda_worker_alias_arns" {
  description = "Worker alias name to its ARN, live plus one alias per event source, the targets the event source mappings will invoke"
  value       = local.lambda_api_enabled ? merge({ live = module.lambda_api[0].workers["worker"].alias_arn }, module.lambda_api[0].workers["worker"].extra_alias_arns) : {}
}

output "lambda_worker_event_source_mappings" {
  description = "Worker alias name to its event source mapping's UUID, empty until lambda_api_enabled is true. Every mapping stays disabled until lambda_api_consumers_enabled is true."
  value       = { for alias, mapping in module.lambda_worker_event_source : alias => mapping.event_source_mapping_uuids[alias] }
}
