variable "registry_downloads_concurrency" {
  description = "Reserved concurrency for the public registry download function. It caps how much of the account's Lambda concurrency anonymous callers can hold, so the api and worker functions keep theirs."
  type        = number
  default     = 10

  validation {
    condition     = var.registry_downloads_concurrency >= 1 && floor(var.registry_downloads_concurrency) == var.registry_downloads_concurrency
    error_message = "registry_downloads_concurrency must be a whole number of at least 1."
  }
}

locals {
  registry_downloads_name = "${local.prefix}-registry-downloads"

  registry_downloads_object_arns = [
    for prefix in ["registry/providers", "registry/modules"] : "${module.artifacts.bucket_arn}/${prefix}/*"
  ]
}

data "archive_file" "registry_downloads" {
  type             = "zip"
  source_dir       = "${path.module}/registry_downloads"
  excludes         = ["__pycache__"]
  output_file_mode = "0755"
  output_path      = "${path.module}/.terraform/registry_downloads.zip"
}

data "aws_iam_policy_document" "registry_downloads_trust" {
  statement {
    effect  = "Allow"
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "registry_downloads" {
  name               = "${local.registry_downloads_name}-lambda"
  description        = "Streams registry files. Deletes stream tickets, reads published registry objects and writes its own logs"
  assume_role_policy = data.aws_iam_policy_document.registry_downloads_trust.json

  tags = { Component = "registry-downloads" }
}

resource "aws_cloudwatch_log_group" "registry_downloads" {
  name              = "/aws/lambda/${local.registry_downloads_name}"
  retention_in_days = 7

  tags = { Component = "registry-downloads" }
}

resource "aws_iam_role_policy" "registry_downloads" {
  name = "runtime"
  role = aws_iam_role.registry_downloads.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "WriteOwnLogs"
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.registry_downloads.arn}:*"
      },
      {
        Sid      = "SpendStreamTickets"
        Effect   = "Allow"
        Action   = ["dynamodb:DeleteItem"]
        Resource = module.dynamodb.table_arns["registry"]
        Condition = {
          "ForAllValues:StringLike" = { "dynamodb:LeadingKeys" = ["STREAM#*"] }
          Null                      = { "dynamodb:LeadingKeys" = "false" }
        }
      },
      {
        Sid      = "ReadRegistryObjects"
        Effect   = "Allow"
        Action   = ["s3:GetObject"]
        Resource = local.registry_downloads_object_arns
      },
      {
        Sid      = "DecryptArtifactsOnly"
        Effect   = "Allow"
        Action   = ["kms:Decrypt"]
        Resource = module.artifacts.kms_key_arn
        Condition = {
          StringEquals = { "kms:ViaService" = "s3.${var.aws_region}.amazonaws.com" }
          StringLike = {
            "kms:EncryptionContext:aws:s3:arn" = concat([module.artifacts.bucket_arn], local.registry_downloads_object_arns)
          }
        }
      },
    ]
  })
}

resource "aws_lambda_function" "registry_downloads" {
  function_name = local.registry_downloads_name
  description   = "Streams provider zips and large module archives to the holder of a single-use ticket"
  role          = aws_iam_role.registry_downloads.arn

  runtime       = "python3.13"
  handler       = "run.sh"
  architectures = ["arm64"]
  layers        = ["arn:aws:lambda:${var.aws_region}:753240598075:layer:LambdaAdapterLayerArm64:28"]
  memory_size   = 512
  timeout       = 300

  reserved_concurrent_executions = var.registry_downloads_concurrency

  filename         = data.archive_file.registry_downloads.output_path
  source_code_hash = data.archive_file.registry_downloads.output_base64sha256

  environment {
    variables = {
      AWS_LAMBDA_EXEC_WRAPPER      = "/opt/bootstrap"
      AWS_LWA_INVOKE_MODE          = "response_stream"
      AWS_LWA_PORT                 = "8080"
      AWS_LWA_READINESS_CHECK_PATH = "/health"
      ARTIFACTS_BUCKET             = module.artifacts.bucket
      REGISTRY_TABLE               = module.dynamodb.table_names["registry"]
    }
  }

  logging_config {
    log_format = "Text"
    log_group  = aws_cloudwatch_log_group.registry_downloads.name
  }

  tags = { Component = "registry-downloads" }

  depends_on = [aws_iam_role_policy.registry_downloads]
}

resource "aws_lambda_function_url" "registry_downloads" {
  function_name      = aws_lambda_function.registry_downloads.function_name
  authorization_type = "NONE"
  invoke_mode        = "RESPONSE_STREAM"
}

resource "aws_lambda_permission" "registry_downloads_url" {
  statement_id           = "AllowPublicFunctionUrl"
  action                 = "lambda:InvokeFunctionUrl"
  function_name          = aws_lambda_function.registry_downloads.function_name
  principal              = "*"
  function_url_auth_type = "NONE"
}

resource "aws_lambda_permission" "registry_downloads_invoke" {
  statement_id             = "AllowPublicInvokeThroughFunctionUrl"
  action                   = "lambda:InvokeFunction"
  function_name            = aws_lambda_function.registry_downloads.function_name
  principal                = "*"
  invoked_via_function_url = true
}
