data "aws_kms_alias" "ssm" {
  name = "alias/aws/ssm"
}

locals {
  github_org_id  = "185014056"
  github_repo_id = "1375403660"

  github_subject_prefix = "repo:WebbPulse@${local.github_org_id}/WebbPulse-Terraform@${local.github_repo_id}"

  github_deploy_branch = var.environment == "production" ? "main" : "staging"

  artifacts_account_id = "432410731887"

  codeartifact_domain_arn = "arn:aws:codeartifact:${var.aws_region}:${local.artifacts_account_id}:domain/webbpulse"

  codeartifact_repository_arns = [
    for name in ["npm", "npm-store", "pypi-store", "python", "shared"] :
    "arn:aws:codeartifact:${var.aws_region}:${local.artifacts_account_id}:repository/webbpulse/${name}"
  ]

  codeartifact_package_arns = [
    for name in ["npm", "npm-store", "pypi-store", "python", "shared"] :
    "arn:aws:codeartifact:${var.aws_region}:${local.artifacts_account_id}:package/webbpulse/${name}/*"
  ]

  shared_base_image_repository_arn = "arn:aws:ecr:${var.aws_region}:${local.artifacts_account_id}:repository/webbpulse/python-lambda-base"

  lambda_domain_function_arns = [
    for name in sort(keys(local.lambda_domains_declared)) :
    "arn:aws:lambda:${var.aws_region}:${data.aws_caller_identity.current.account_id}:function:${local.prefix}-${name}"
  ]

  lambda_api_function_arns = [
    for name in ["api", "worker"] :
    "arn:aws:lambda:${var.aws_region}:${data.aws_caller_identity.current.account_id}:function:${local.prefix}-${name}"
  ]

  github_actions_lambda_api_statements = [
    {
      sid = "LambdaApiZipDeploy"
      actions = [
        "lambda:GetFunction",
        "lambda:GetFunctionConfiguration",
        "lambda:UpdateFunctionCode",
        "lambda:PublishVersion",
        "lambda:GetAlias",
        "lambda:UpdateAlias",
      ]
      resources = concat(local.lambda_api_function_arns, [for arn in local.lambda_api_function_arns : "${arn}:*"])
    },
  ]

  lambda_artifact_bucket_arn = "arn:aws:s3:::webbpulse-lambda-artifacts-${data.aws_caller_identity.current.account_id}-${var.aws_region}"

  github_actions_lambda_artifact_statements = [
    {
      sid       = "LambdaArtifactObjects"
      actions   = ["s3:GetObject", "s3:PutObject"]
      resources = ["${local.lambda_artifact_bucket_arn}/lambda/*"]
    },
    {
      sid       = "LambdaArtifactList"
      actions   = ["s3:ListBucket"]
      resources = [local.lambda_artifact_bucket_arn]
    },
  ]

  github_actions_codeartifact_statements = [
    {
      sid       = "CodeArtifactToken"
      actions   = ["codeartifact:GetAuthorizationToken"]
      resources = [local.codeartifact_domain_arn]
    },
    {
      sid = "CodeArtifactRead"
      actions = [
        "codeartifact:DescribePackageVersion",
        "codeartifact:DescribeRepository",
        "codeartifact:GetPackageVersionAsset",
        "codeartifact:GetPackageVersionReadme",
        "codeartifact:GetRepositoryEndpoint",
        "codeartifact:ListPackageVersionAssets",
        "codeartifact:ListPackageVersionDependencies",
        "codeartifact:ListPackageVersions",
        "codeartifact:ListPackages",
        "codeartifact:ReadFromRepository",
      ]
      resources = concat(local.codeartifact_repository_arns, local.codeartifact_package_arns)
    },
    {
      sid       = "CodeArtifactBearerToken"
      actions   = ["sts:GetServiceBearerToken"]
      resources = ["*"]
      condition = {
        StringEquals = {
          "sts:AWSServiceName" = ["codeartifact.amazonaws.com"]
        }
      }
    },
  ]

  github_actions_ecr_public_statements = [
    {
      sid       = "EcrPublicToken"
      actions   = ["ecr-public:GetAuthorizationToken"]
      resources = ["*"]
    },
    {
      sid       = "EcrPublicBearerToken"
      actions   = ["sts:GetServiceBearerToken"]
      resources = ["*"]
    },
  ]

  github_actions_gate_statements = [for statement in concat([
    {
      sid     = "ReadGateParameters"
      actions = ["ssm:GetParameter"]
      resources = [
        one(module.access_gate[*].origin_verify_ssm_parameter_arn),
        one(module.access_gate[*].signing_key_ssm_parameter_arn),
      ]
    },
    {
      sid       = "DecryptGateParameters"
      actions   = ["kms:Decrypt"]
      resources = [data.aws_kms_alias.ssm.target_key_arn]
      condition = {
        StringEquals = { "kms:ViaService" = ["ssm.${var.aws_region}.amazonaws.com"] }
      }
    },
    ], var.environment == "staging" ? [
    {
      sid       = "ReadGateAuthorizerPackage"
      actions   = ["lambda:GetFunction"]
      resources = [one(module.access_gate[*].authorizer_function_arn)]
    },
  ] : []) : statement if local.access_gate_enabled]

  github_actions_e2e_statements = concat([
    {
      sid       = "E2EReadGatewayRoutes"
      actions   = ["apigateway:GET"]
      resources = [module.api.api_arn, "${module.api.api_arn}/*"]
    },
    {
      sid       = "E2EReadAccessLog"
      actions   = ["logs:FilterLogEvents"]
      resources = [module.api.access_log_group_arn, "${module.api.access_log_group_arn}:*"]
    },
    ], var.environment == "staging" ? [
    {
      sid       = "E2EMintStagingIdentityToken"
      actions   = ["kms:Sign", "kms:GetPublicKey"]
      resources = module.identity.signing_key_arns
    },
    {
      sid       = "E2EFindNotificationReceiver"
      actions   = ["lambda:GetFunctionUrlConfig"]
      resources = [aws_lambda_function.e2e_notification_receiver[0].arn]
    },
  ] : [])
}

module "github_actions_role" {
  source  = "terraform.webbpulse.com/WebbPulse/platform-modules/aws//modules/github-actions-role"
  version = "~> 2.49"

  role_name = "${local.prefix}-github-actions-deploy"

  subjects = ["${local.github_subject_prefix}:environment:${var.environment}"]

  lambda_image_deploy = {
    function_arns = local.lambda_domain_function_arns
  }

  ecr_push = {
    repository_arns      = module.registry.repository_arns_list
    pull_repository_arns = [local.shared_base_image_repository_arn]
  }

  spa_deploy = {
    bucket_arns       = [module.frontend.bucket_arn]
    distribution_arns = [module.frontend.distribution_arn]
  }

  policy_statements = concat(local.github_actions_codeartifact_statements, local.github_actions_ecr_public_statements, local.github_actions_gate_statements, local.github_actions_e2e_statements, local.github_actions_lambda_artifact_statements, local.github_actions_lambda_api_statements)
}

module "github_actions_ci_role" {
  source  = "terraform.webbpulse.com/WebbPulse/platform-modules/aws//modules/github-actions-role"
  version = "~> 2.49"

  role_name        = "${local.prefix}-github-actions-ci"
  role_description = "Read-only CodeArtifact access for pull request CI in WebbPulse/WebbPulse-Terraform. Deploy permissions live on the separate github-actions-deploy role."

  create_oidc_provider = false
  oidc_provider_arn    = module.github_actions_role.oidc_provider_arn

  subjects = [
    "${local.github_subject_prefix}:pull_request",
    "${local.github_subject_prefix}:ref:refs/heads/${local.github_deploy_branch}",
  ]

  inline_policy_name = "codeartifact-read"

  policy_statements = local.github_actions_codeartifact_statements
}
