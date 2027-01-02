locals {
  lambda_api_tables = [
    "audit",
    "config-versions",
    "github",
    "notification-configurations",
    "policy-sets",
    "projects",
    "rate-limits",
    "registry",
    "runs",
    "users",
    "variables",
    "vcs-uploads",
    "workspaces",
  ]

  lambda_worker_queue_sources = {
    run_confirmations = {
      queue_arn                       = module.run_confirmations.queue_arn
      batch_size                      = 1
      maximum_batching_window_seconds = 0
    }
    run_task_failures = {
      queue_arn                       = module.run_task_failures.queue_arn
      batch_size                      = 1
      maximum_batching_window_seconds = 0
    }
    vcs_ingest = {
      queue_arn                       = module.vcs_ingest.queue_arn
      batch_size                      = 1
      maximum_batching_window_seconds = 0
    }
    github_webhooks = {
      queue_arn                       = module.github_webhooks.queue_arn
      batch_size                      = 1
      maximum_batching_window_seconds = 0
    }
    workspace_cleanup = {
      queue_arn                       = module.workspace_cleanup.queue_arn
      batch_size                      = 1
      maximum_batching_window_seconds = 0
    }
    aws_connect = {
      queue_arn                       = module.aws_connect.queue_arn
      batch_size                      = 1
      maximum_batching_window_seconds = 0
    }
    run_notifications = {
      queue_arn                       = module.run_notifications.queue_arn
      batch_size                      = 1
      maximum_batching_window_seconds = 0
    }
    registry_ingest = {
      queue_arn                       = module.registry_ingest.queue_arn
      batch_size                      = 1
      maximum_batching_window_seconds = 0
    }
  }

  lambda_worker_stream_sources = {
    vcs_run_reports = {
      stream_arn                         = module.dynamodb.stream_arns["runs"]
      batch_size                         = 10
      maximum_batching_window_in_seconds = 1
      maximum_retry_attempts             = 2
      filter_patterns = [
        jsonencode({
          eventName = ["INSERT", "MODIFY"]
          dynamodb  = { NewImage = { source = { S = [{ prefix = "vcs_" }] } } }
        }),
        jsonencode({
          eventName = ["MODIFY"]
          dynamodb = {
            NewImage = {
              status      = { S = ["applied", "planned_and_finished", "errored", "cancelled", "discarded"] }
              finished_at = { S = [{ exists = false }] }
            }
          }
        }),
        jsonencode({
          eventName = ["INSERT"]
          dynamodb  = { NewImage = { collection = { S = ["run"] } } }
        }),
        jsonencode({
          eventName = ["MODIFY"]
          dynamodb = {
            NewImage = {
              collection = { S = ["run"] }
              status     = { S = local.run_notification_statuses }
            }
          }
        }),
      ]
    }
  }

  run_notification_statuses = [
    "planning",
    "awaiting_confirmation",
    "applying",
    "applied",
    "planned_and_finished",
    "discarded",
    "errored",
    "cancelled",
  ]

  dynamodb_write_actions = [
    "dynamodb:GetItem",
    "dynamodb:PutItem",
    "dynamodb:UpdateItem",
    "dynamodb:DeleteItem",
    "dynamodb:Query",
    "dynamodb:Scan",
    "dynamodb:BatchGetItem",
    "dynamodb:BatchWriteItem",
    "dynamodb:TransactWriteItems",
    "dynamodb:TransactGetItems",
    "dynamodb:DescribeTable",
    "dynamodb:ConditionCheckItem",
  ]

  bucket_statements = {
    for label, statements in {
      State     = module.state.read_write_policy_statements
      Artifacts = module.artifacts.read_write_policy_statements
      } : label => [
      for statement in statements : merge(statement, { Sid = "${label}Bucket${statement.Sid}" })
    ]
  }
}

locals {
  lambda_api_statements_by_domain = {
    workspaces = [
      {
        Sid      = "DeleteADeletedWorkspacesFinishedRuns"
        Effect   = "Allow"
        Action   = ["dynamodb:DeleteItem"]
        Resource = [module.dynamodb.table_arns["runs"]]
      },
      {
        Sid      = "QueueADeletedWorkspacesObjectCleanup"
        Effect   = "Allow"
        Action   = ["sqs:SendMessage"]
        Resource = [module.workspace_cleanup.queue_arn]
      },
    ]
    github = [
      {
        Sid      = "WriteTheGitHubAppCredentialsFromTheManifestFlow"
        Effect   = "Allow"
        Action   = ["secretsmanager:PutSecretValue", "secretsmanager:UpdateSecretVersionStage"]
        Resource = [module.app_secrets.arns["app"]]
      },
      {
        Sid      = "DescribeTheAppSecretForSecretStoreWrites"
        Effect   = "Allow"
        Action   = ["secretsmanager:DescribeSecret"]
        Resource = [module.app_secrets.arns["app"]]
      },
      {
        Sid      = "QueueVerifiedWebhookDeliveries"
        Effect   = "Allow"
        Action   = ["sqs:SendMessage"]
        Resource = [module.github_webhooks.queue_arn]
      },
      {
        Sid      = "QueueSemverTagPushesForTheRegistry"
        Effect   = "Allow"
        Action   = ["sqs:SendMessage"]
        Resource = [module.registry_ingest.queue_arn]
      },
    ]
    registry = [
      {
        Sid      = "QueueTagSyncsAndTheirTagsForTheRegistry"
        Effect   = "Allow"
        Action   = ["sqs:SendMessage"]
        Resource = [module.registry_ingest.queue_arn]
      },
      {
        Sid      = "ReadTheProviderSigningPublicKey"
        Effect   = "Allow"
        Action   = ["ssm:GetParameter"]
        Resource = [for parameter in aws_ssm_parameter.provider_signing : parameter.arn]
      },
    ]
    runs = concat([
      {
        Sid      = "StartAndStopRunExecutions"
        Effect   = "Allow"
        Action   = ["states:StartExecution", "states:StopExecution", "states:DescribeExecution"]
        Resource = [module.run_state_machine.arn, "${replace(module.run_state_machine.arn, ":stateMachine:", ":execution:")}:*"]
      },
      {
        Sid      = "ResolveARunsTaskTokens"
        Effect   = "Allow"
        Action   = ["states:SendTaskSuccess", "states:SendTaskFailure", "states:SendTaskHeartbeat"]
        Resource = ["*"]
      },
      {
        Sid      = "ReadRunnerLogs"
        Effect   = "Allow"
        Action   = ["logs:GetLogEvents", "logs:DescribeLogStreams"]
        Resource = ["${aws_cloudwatch_log_group.runner.arn}:*"]
      },
      {
        Sid      = "WriteIngestedConfigVersions"
        Effect   = "Allow"
        Action   = ["dynamodb:PutItem"]
        Resource = [module.dynamodb.table_arns["config-versions"]]
      },
      {
        Sid      = "RecordBoundRepositoryIds"
        Effect   = "Allow"
        Action   = ["dynamodb:UpdateItem"]
        Resource = [module.dynamodb.table_arns["workspaces"]]
      },
      {
        Sid      = "VendRunPhaseCredentials"
        Effect   = "Allow"
        Action   = ["sts:AssumeRole"]
        Resource = [aws_iam_role.run_credentials.arn]
      },
      {
        Sid      = "QueueRunNotificationDeliveries"
        Effect   = "Allow"
        Action   = ["sqs:SendMessage", "sqs:GetQueueUrl"]
        Resource = [module.run_notifications.queue_arn]
      },
      {
        Sid      = "DescribeRunnerTasksForTokenExchange"
        Effect   = "Allow"
        Action   = ["ecs:DescribeTasks"]
        Resource = ["${replace(module.runner.cluster_arn, ":cluster/", ":task/")}/*"]
      },
      {
        Sid      = "StopTheRunnerTaskOfACancelledPlan"
        Effect   = "Allow"
        Action   = ["ecs:StopTask"]
        Resource = ["${replace(module.runner.cluster_arn, ":cluster/", ":task/")}/*"]
      },
      ], local.oidc_issuer_enabled ? [
      {
        Sid      = "SignWorkloadIdentityTokens"
        Effect   = "Allow"
        Action   = ["kms:Sign"]
        Resource = [local.oidc_active_key]
      },
      ] : [], local.access_gate_enabled ? [
      {
        Sid      = "ReadTheGateHeaderForRunApiTokens"
        Effect   = "Allow"
        Action   = ["ssm:GetParameter"]
        Resource = [one(module.access_gate[*].origin_verify_ssm_parameter_arn)]
      },
    ] : [])
  }
}

locals {
  lambda_api_environment = merge(
    {
      ENVIRONMENT  = var.environment
      SERVICE_NAME = "${local.project}-api"
      CORS_ORIGINS = local.cors_origins
      SITE_URL     = local.frontend_url
      LOG_LEVEL    = "INFO"

      DYNAMODB_TABLE_PREFIX = local.prefix

      GITHUB_APP_SLUG = var.github_app_slug
      API_BASE_URL    = "https://${local.api_host}"

      REGISTRY_STREAM_ID = aws_lambda_function_url.registry_downloads.url_id

      IDENTITY_TABLE_PREFIX = local.prefix

      STATE_BUCKET      = module.state.bucket
      STATE_KMS_KEY_ARN = module.state.kms_key_arn
      ARTIFACTS_BUCKET  = module.artifacts.bucket
      RUNNER_LOG_GROUP  = aws_cloudwatch_log_group.runner.name

      RUN_STATE_MACHINE_ARN = module.run_state_machine.arn

      WORKSPACE_CLEANUP_QUEUE_URL = module.workspace_cleanup.queue_url
      GITHUB_WEBHOOKS_QUEUE_URL   = module.github_webhooks.queue_url
      REGISTRY_INGEST_QUEUE_URL   = module.registry_ingest.queue_url
      AWS_CONNECT_TOPIC_ARN       = aws_sns_topic.aws_connect.arn

      PROVIDER_SIGNING_KEY_PARAMETER    = local.provider_signing_parameters.public_key
      PROVIDER_SIGNING_KEY_ID_PARAMETER = local.provider_signing_parameters.key_id

      RUNNER_TASK_ROLE_ARN = join(",", sort(values(module.runner.task_role_arns)))
      RUNNER_CLUSTER_ARN   = module.runner.cluster_arn

      RUN_CREDENTIALS_ROLE_ARN         = aws_iam_role.run_credentials.arn
      RUN_STATE_ROLE_ARN               = aws_iam_role.run_state.arn
      RUN_CREDENTIALS_DURATION_SECONDS = tostring(var.run_credentials_duration_seconds)
      ORGANIZATION_ID                  = var.organization_id

      OIDC_ISSUER_URL      = local.oidc_issuer_enabled ? local.oidc_issuer_url : ""
      OIDC_SIGNING_KEY_ARN = local.oidc_active_key

      APP_SECRETS_ARN = module.app_secrets.arns["app"]

      OTEL_EXPORTER_OTLP_TRACES_ENDPOINT = "https://xray.${var.aws_region}.amazonaws.com/v1/traces"
    },

    {
      IDENTITY_ENVIRONMENT       = var.environment
      IDENTITY_RP_NAME           = var.identity_rp_name
      IDENTITY_PRODUCT_NAME      = "WebbPulse Terraform"
      IDENTITY_SUPPORT_EMAIL     = "tyler@webbpulse.com"
      IDENTITY_FRONTEND_BASE_URL = "https://${local.host}"

      IDENTITY_REGISTRATION_ENABLED = "false"

      IDENTITY_TOTP_CIPHER = "secret"

      IDENTITY_EPHEMERAL_USERS_ENABLED = tostring(local.ephemeral_users_enabled)

      IDENTITY_PASSKEYS_ENABLED      = tostring(local.passkeys_enabled)
      IDENTITY_PASSKEYS_PASSWORDLESS = tostring(local.passkeys_passwordless)
    },

    module.identity.identity_environment,

    local.identity_device_environment,
    local.access_gate_enabled ? {
      ORIGIN_VERIFY_PARAMETER = one(module.access_gate[*].origin_verify_ssm_parameter_name)
    } : {},

    module.transaction_search.otel_environment_variables,
  )

  lambda_environment_budget_bytes = 3584
}

output "lambda_environment_bytes" {
  description = "The -api function's environment as Lambda measures it, the compact JSON of its variables, against a 4096 byte hard limit. The -worker function inherits it."
  value       = { api = length(jsonencode(local.lambda_api_environment)) }

  precondition {
    condition     = length(jsonencode(local.lambda_api_environment)) <= local.lambda_environment_budget_bytes
    error_message = "The -api function's environment exceeds the ${local.lambda_environment_budget_bytes} byte budget, and Lambda refuses anything over 4096 at apply. Derive the value in code instead of adding a variable."
  }
}

resource "aws_cloudwatch_log_group" "retired_domain" {
  for_each = toset(["workspaces", "runs", "github", "registry"])

  name              = "/aws/lambda/${local.prefix}-${each.key}"
  retention_in_days = 7

  lifecycle {
    prevent_destroy = true
  }
}

moved {
  from = module.lambda_domain["workspaces"].aws_cloudwatch_log_group.this
  to   = aws_cloudwatch_log_group.retired_domain["workspaces"]
}

moved {
  from = module.lambda_domain["runs"].aws_cloudwatch_log_group.this
  to   = aws_cloudwatch_log_group.retired_domain["runs"]
}

moved {
  from = module.lambda_domain["github"].aws_cloudwatch_log_group.this
  to   = aws_cloudwatch_log_group.retired_domain["github"]
}

moved {
  from = module.lambda_domain["registry"].aws_cloudwatch_log_group.this
  to   = aws_cloudwatch_log_group.retired_domain["registry"]
}
