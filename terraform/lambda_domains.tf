locals {
  lambda_domains_declared = {
    workspaces = {
      memory            = 512
      timeout           = local.lambda_domain_timeout
      tables            = ["workspaces", "projects", "variables", "config-versions", "users", "rate-limits", "notification-configurations", "audit"]
      read_tables       = ["runs"]
      buckets           = true
      own_image_tag     = false
      sqs_event_sources = {}
      stream_sources    = {}
    }
    runs = {
      memory        = 512
      timeout       = local.lambda_domain_timeout
      tables        = ["runs", "vcs-uploads", "notification-configurations", "audit"]
      read_tables   = ["workspaces", "variables", "config-versions", "users"]
      buckets       = true
      own_image_tag = false
      sqs_event_sources = {
        run_confirmations = {
          queue_arn                       = module.run_confirmations.queue_arn
          batch_size                      = 1
          maximum_batching_window_seconds = 0
          enabled                         = local.lambda_domain_consumers_enabled
        }
        run_task_failures = {
          queue_arn                       = module.run_task_failures.queue_arn
          batch_size                      = 1
          maximum_batching_window_seconds = 0
          enabled                         = local.lambda_domain_consumers_enabled
        }
        vcs_ingest = {
          queue_arn                       = module.vcs_ingest.queue_arn
          batch_size                      = 1
          maximum_batching_window_seconds = 0
          enabled                         = local.lambda_domain_consumers_enabled
        }
        github_webhooks = {
          queue_arn                       = module.github_webhooks.queue_arn
          batch_size                      = 1
          maximum_batching_window_seconds = 0
          enabled                         = local.lambda_domain_consumers_enabled
        }
        workspace_cleanup = {
          queue_arn                       = module.workspace_cleanup.queue_arn
          batch_size                      = 1
          maximum_batching_window_seconds = 0
          enabled                         = local.lambda_domain_consumers_enabled
        }
        aws_connect = {
          queue_arn                       = module.aws_connect.queue_arn
          batch_size                      = 1
          maximum_batching_window_seconds = 0
          enabled                         = local.lambda_domain_consumers_enabled
        }
        run_notifications = {
          queue_arn                       = module.run_notifications.queue_arn
          batch_size                      = 1
          maximum_batching_window_seconds = 0
          enabled                         = local.lambda_domain_consumers_enabled
        }
      }
      stream_sources = {
        vcs_run_reports = {
          stream_arn                         = module.dynamodb.stream_arns["runs"]
          batch_size                         = 10
          maximum_batching_window_in_seconds = 1
          maximum_retry_attempts             = 2
          enabled                            = local.lambda_domain_consumers_enabled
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
    }
    github = {
      memory            = 256
      timeout           = local.lambda_domain_timeout
      tables            = ["github", "audit"]
      read_tables       = ["users"]
      buckets           = false
      own_image_tag     = true
      sqs_event_sources = {}
      stream_sources    = {}
    }
    registry = {
      memory        = 512
      timeout       = local.registry_timeout
      tables        = ["registry"]
      read_tables   = ["users", "workspaces"]
      buckets       = false
      own_image_tag = true
      sqs_event_sources = {
        registry_ingest = {
          queue_arn                       = module.registry_ingest.queue_arn
          batch_size                      = 1
          maximum_batching_window_seconds = 0
          enabled                         = local.lambda_domain_consumers_enabled
        }
      }
      stream_sources = {}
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

  domain_functions_enabled = var.bootstrap_image_tag != ""

  lambda_domains = local.domain_functions_enabled ? {
    for name, domain in local.lambda_domains_declared : name => domain
    if !domain.own_image_tag || lookup(var.domain_image_tags, name, "") != ""
  } : {}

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

  dynamodb_read_actions = [
    "dynamodb:GetItem",
    "dynamodb:Query",
    "dynamodb:Scan",
    "dynamodb:BatchGetItem",
    "dynamodb:DescribeTable",
  ]

  lambda_domain_write_arns = {
    for name, domain in local.lambda_domains : name => flatten([
      for table in domain.tables : [
        module.dynamodb.table_arns[table],
        "${module.dynamodb.table_arns[table]}/index/*",
      ]
    ])
  }

  bucket_statements = {
    for label, statements in {
      State     = module.state.read_write_policy_statements
      Artifacts = module.artifacts.read_write_policy_statements
      } : label => [
      for statement in statements : merge(statement, { Sid = "${label}Bucket${statement.Sid}" })
    ]
  }

  lambda_domain_read_arns = {
    for name, domain in local.lambda_domains : name => flatten([
      for table in domain.read_tables : [
        module.dynamodb.table_arns[table],
        "${module.dynamodb.table_arns[table]}/index/*",
      ]
    ])
  }
}

module "lambda_domain" {
  for_each = local.lambda_domains

  source  = "terraform.webbpulse.com/WebbPulse/platform-modules/aws//modules/lambda-function"
  version = "2.89.0"

  function_name = "${local.prefix}-${each.key}"
  role_name     = "${local.prefix}-${each.key}-lambda"

  package_type = "Image"

  architectures = ["arm64"]
  memory_size   = each.value.memory

  timeout = each.value.timeout

  sqs_event_sources             = each.value.sqs_event_sources
  dynamodb_stream_event_sources = each.value.stream_sources

  code = {
    image_uri = "${module.registry.repository_urls[each.key]}:${lookup(var.domain_image_tags, each.key, var.bootstrap_image_tag)}"
  }

  environment_variables = local.lambda_domain_environment[each.key]

  log_retention_days           = 7
  log_format                   = "JSON"
  application_log_level        = "INFO"
  system_log_level             = "INFO"
  set_logging_config_log_group = true

  tracing_mode             = "Active"
  attach_xray_write_policy = true

  enable_log_write = true
  enable_xray      = true
  app_secret_arns  = [module.app_secrets.arns["app"]]

  kms_key_arns     = each.key == "runs" && local.access_gate_enabled ? [data.aws_kms_alias.ssm.target_key_arn] : []
  kms_via_services = each.key == "runs" && local.access_gate_enabled ? ["ssm.${var.aws_region}.amazonaws.com"] : []
}

locals {
  lambda_domain_extra_statements = {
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
    registry = concat(local.bucket_statements["Artifacts"], [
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
    ])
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

resource "aws_iam_role_policy" "lambda_domain" {
  for_each = local.lambda_domains

  name = "${each.key}-runtime"
  role = module.lambda_domain[each.key].role_id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat(
      [
        {
          Sid      = "ReadWriteOwnTables"
          Effect   = "Allow"
          Action   = local.dynamodb_write_actions
          Resource = local.lambda_domain_write_arns[each.key]
        },
      ],
      length(local.lambda_domain_read_arns[each.key]) > 0 ? [
        {
          Sid      = "ReadSharedTables"
          Effect   = "Allow"
          Action   = local.dynamodb_read_actions
          Resource = local.lambda_domain_read_arns[each.key]
        },
      ] : [],
      each.value.buckets ? local.bucket_statements["State"] : [],
      each.value.buckets ? local.bucket_statements["Artifacts"] : [],
      local.lambda_domain_extra_statements[each.key],
    )
  })
}

locals {
  lambda_domain_environment = { for name in concat(keys(local.lambda_domains), local.lambda_api_enabled ? ["api"] : []) : name => merge(
    {
      ENVIRONMENT  = var.environment
      SERVICE_NAME = "${local.project}-${name}"
      CORS_ORIGINS = local.cors_origins
      SITE_URL     = local.frontend_url
      LOG_LEVEL    = "INFO"

      DYNAMODB_TABLE_PREFIX = local.prefix

      GITHUB_APP_SLUG = var.github_app_slug
      API_BASE_URL    = "https://${local.api_host}"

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
    contains(["runs", "api"], name) && local.access_gate_enabled ? {
      ORIGIN_VERIFY_PARAMETER = one(module.access_gate[*].origin_verify_ssm_parameter_name)
    } : {},

    module.transaction_search.otel_environment_variables,
  ) }

  lambda_environment_budget_bytes = 3584
}

output "lambda_environment_bytes" {
  description = "Each domain function's environment as Lambda measures it, the compact JSON of its variables, against a 4096 byte hard limit"
  value       = { for name, environment in local.lambda_domain_environment : name => length(jsonencode(environment)) }

  precondition {
    condition = alltrue([
      for environment in values(local.lambda_domain_environment) : length(jsonencode(environment)) <= local.lambda_environment_budget_bytes
    ])
    error_message = "A domain function's environment exceeds the ${local.lambda_environment_budget_bytes} byte budget, and Lambda refuses anything over 4096 at apply. Derive the value in code instead of adding a variable."
  }
}
