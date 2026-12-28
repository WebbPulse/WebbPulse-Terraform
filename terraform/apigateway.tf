locals {
  workspaces_routes = merge(
    {
      "GET /api/v1/workspaces"  = { integration = "api" }
      "POST /api/v1/workspaces" = { integration = "api" }
    },
    {
      for method in ["GET", "PATCH", "DELETE"] :
      "${method} /api/v1/workspaces/{workspace_id}" => { integration = "api" }
    },
    {
      "GET /api/v1/workspaces/{workspace_id}/variables"       = { integration = "api" }
      "PUT /api/v1/workspaces/{workspace_id}/variables/{key}" = { integration = "api" }
      "GET /api/v1/workspaces/{workspace_id}/variables/{key}" = { integration = "api" }
    },
    {
      "DELETE /api/v1/workspaces/{workspace_id}/variables/{key}" = { integration = "api" }
    },
    {
      "POST /api/v1/workspaces/{workspace_id}/config-versions" = { integration = "api" }
      "GET /api/v1/workspaces/{workspace_id}/config-versions"  = { integration = "api" }
    },
    {
      "GET /api/v1/workspaces/{workspace_id}/config-versions/{config_version_id}" = { integration = "api" }
    },
    {
      "GET /api/v1/workspaces/{workspace_id}/state-versions"                    = { integration = "api" }
      "GET /api/v1/workspaces/{workspace_id}/state-versions/{state_version_id}" = { integration = "api" }
    },
    {
      "POST /api/v1/workspaces/{workspace_id}/state-versions/{state_version_id}/download" = { integration = "api" }
    },
    {
      "GET /api/v1/workspaces/{workspace_id}/outputs" = { integration = "api" }
    },
    {
      "POST /api/v1/workspaces/{workspace_id}/run-role/check"       = { integration = "api" }
      "GET /api/v1/workspaces/{workspace_id}/run-role/check"        = { integration = "api" }
      "POST /api/v1/workspaces/{workspace_id}/run-role/quick-setup" = { integration = "api" }
    },
    {
      "GET /api/v1/workspaces/{workspace_id}/notification-configurations"  = { integration = "api" }
      "POST /api/v1/workspaces/{workspace_id}/notification-configurations" = { integration = "api" }
    },
    {
      for method in ["GET", "PATCH", "DELETE"] :
      "${method} /api/v1/workspaces/{workspace_id}/notification-configurations/{notification_id}" => { integration = "api" }
    },
    {
      "POST /api/v1/workspaces/{workspace_id}/notification-configurations/{notification_id}/actions/verify" = { integration = "api" }
    },
    {
      "GET /api/v1/workspaces/{workspace_id}/run-triggers"  = { integration = "api" }
      "POST /api/v1/workspaces/{workspace_id}/run-triggers" = { integration = "api" }
    },
    {
      for method in ["GET", "PATCH", "DELETE"] :
      "${method} /api/v1/workspaces/{workspace_id}/run-triggers/{trigger_id}" => { integration = "api" }
    },
    {
      "GET /api/v1/workspaces/{workspace_id}/drift-detection"           = { integration = "api" }
      "PUT /api/v1/workspaces/{workspace_id}/drift-detection"           = { integration = "api" }
      "GET /api/v2/workspaces/{workspace_id}/current-assessment-result" = { integration = "api" }
    },
    {
      "GET /api/v1/projects"  = { integration = "api" }
      "POST /api/v1/projects" = { integration = "api" }
    },
    {
      for method in ["GET", "PATCH", "DELETE"] :
      "${method} /api/v1/projects/{project_id}" => { integration = "api" }
    },
    {
      "POST /api/v1/api-keys"            = { integration = "api" }
      "GET /api/v1/api-keys"             = { integration = "api" }
      "DELETE /api/v1/api-keys/{key_id}" = { integration = "api" }
    },
    {
      "GET /api/v1/audit-events"        = { integration = "api" }
      "GET /api/v1/audit-events/export" = { integration = "api" }
    },
    {
      "GET /api/v1/legal/acceptance"  = { integration = "api" }
      "POST /api/v1/legal/acceptance" = { integration = "api" }
    },
  )

  runs_routes = {
    "POST /api/v1/runs"                           = { integration = "api" }
    "GET /api/v1/runs"                            = { integration = "api" }
    "GET /api/v1/runs/{run_id}"                   = { integration = "api" }
    "POST /api/v1/runs/{run_id}/confirm"          = { integration = "api" }
    "POST /api/v1/runs/{run_id}/cancel"           = { integration = "api" }
    "POST /api/v1/runs/{run_id}/discard"          = { integration = "api" }
    "GET /api/v1/runs/{run_id}/logs"              = { integration = "api" }
    "GET /api/v1/runs/{run_id}/plan"              = { integration = "api" }
    "GET /api/v1/runs/{run_id}/bundle"            = { integration = "api", authorization_type = "NONE" }
    "POST /api/v1/runs/{run_id}/artifact-uploads" = { integration = "api", authorization_type = "NONE" }
    "POST /api/v1/runs/{run_id}/heartbeat"        = { integration = "api", authorization_type = "NONE" }
    "POST /api/v1/runs/{run_id}/credentials"      = { integration = "api", authorization_type = "NONE" }
    "POST /api/v1/runs/{run_id}/phase-result"     = { integration = "api", authorization_type = "NONE" }
    "POST /api/v1/runs/{run_id}/runner-token"     = { integration = "api", authorization_type = "NONE" }
  }

  github_routes = {
    "GET /api/v1/github/app"                                          = { integration = "api" }
    "POST /api/v1/github/app/webhook"                                 = { integration = "api" }
    "POST /api/v1/github/webhooks"                                    = { integration = "api", authorization_type = "NONE" }
    "POST /api/v1/github/app/manifest"                                = { integration = "api" }
    "POST /api/v1/github/app/conversions"                             = { integration = "api" }
    "POST /api/v1/github/install-state"                               = { integration = "api" }
    "POST /api/v1/github/installations"                               = { integration = "api" }
    "GET /api/v1/github/installations"                                = { integration = "api" }
    "POST /api/v1/github/installations/{installation_id}/refresh"     = { integration = "api" }
    "DELETE /api/v1/github/installations/{installation_id}"           = { integration = "api" }
    "GET /api/v1/github/installations/{installation_id}/repositories" = { integration = "api" }
  }

  policies_routes = {
    "GET /api/v1/workspaces/{workspace_id}/policy-sets" = { integration = "api" }
  }

  registry_routes = {
    "GET /v1/modules/{namespace}/{name}/{provider}/versions"                        = { integration = "api", authorization_type = "NONE" }
    "GET /v1/modules/{namespace}/{name}/{provider}/{version}/download"              = { integration = "api", authorization_type = "NONE" }
    "GET /api/v1/registry/modules"                                                  = { integration = "api" }
    "POST /api/v1/registry/modules"                                                 = { integration = "api" }
    "GET /api/v1/registry/modules/{namespace}/{name}/{provider}"                    = { integration = "api" }
    "GET /api/v1/registry/modules/{namespace}/{name}/{provider}/versions/{version}" = { integration = "api" }
    "POST /api/v1/registry/modules/{namespace}/{name}/{provider}/resync"            = { integration = "api" }
    "DELETE /api/v1/registry/modules/{namespace}/{name}/{provider}"                 = { integration = "api" }
    "GET /v1/providers/{namespace}/{type}/versions"                                 = { integration = "api", authorization_type = "NONE" }
    "GET /v1/providers/{namespace}/{type}/{version}/download/{os}/{arch}"           = { integration = "api", authorization_type = "NONE" }
    "GET /api/v1/registry/providers"                                                = { integration = "api" }
    "POST /api/v1/registry/providers"                                               = { integration = "api" }
    "GET /api/v1/registry/providers/{namespace}/{type}"                             = { integration = "api" }
    "POST /api/v1/registry/providers/{namespace}/{type}/resync"                     = { integration = "api" }
    "DELETE /api/v1/registry/providers/{namespace}/{type}"                          = { integration = "api" }
  }

  terraform_login_routes = {
    "POST /api/v1/oauth/authorizations" = { integration = "api", require_identity_jwt = true }
    "POST /v1/oauth/token"              = { integration = "api", authorization_type = "NONE" }
  }

  tfe_routes = {
    "GET /api/v2/ping"                                                     = { integration = "api", authorization_type = "NONE" }
    "GET /api/v2/organizations/{organization}/entitlement-set"             = { integration = "api", authorization_type = "NONE" }
    "GET /api/v2/organizations/{organization}/workspaces"                  = { integration = "api", authorization_type = "NONE" }
    "POST /api/v2/organizations/{organization}/workspaces"                 = { integration = "api", authorization_type = "NONE" }
    "GET /api/v2/organizations/{organization}/workspaces/{workspace_name}" = { integration = "api", authorization_type = "NONE" }
    "GET /api/v2/workspaces/{workspace_id}"                                = { integration = "api", authorization_type = "NONE" }
    "GET /api/v2/workspaces/{workspace_id}/all-vars"                       = { integration = "api", authorization_type = "NONE" }
    "GET /api/v2/workspaces/{workspace_id}/vars"                           = { integration = "api", authorization_type = "NONE" }
    "GET /api/v2/vars"                                                     = { integration = "api", authorization_type = "NONE" }
    "GET /api/v2/organizations/{organization}/varsets"                     = { integration = "api", authorization_type = "NONE" }
    "POST /api/v2/workspaces/{workspace_id}/configuration-versions"        = { integration = "api", authorization_type = "NONE" }
    "GET /api/v2/configuration-versions/{config_version_id}"               = { integration = "api", authorization_type = "NONE" }
    "POST /api/v2/workspaces/{workspace_id}/actions/lock"                  = { integration = "api", authorization_type = "NONE" }
    "POST /api/v2/workspaces/{workspace_id}/actions/unlock"                = { integration = "api", authorization_type = "NONE" }
    "POST /api/v2/workspaces/{workspace_id}/actions/force-unlock"          = { integration = "api", authorization_type = "NONE" }
    "GET /api/v2/workspaces/{workspace_id}/current-state-version"          = { integration = "api", authorization_type = "NONE" }
    "GET /api/v2/workspaces/{workspace_id}/current-state-version-outputs"  = { integration = "api", authorization_type = "NONE" }
    "POST /api/v2/workspaces/{workspace_id}/state-versions"                = { integration = "api", authorization_type = "NONE" }
    "GET /api/v2/state-versions/{state_version_id}"                        = { integration = "api", authorization_type = "NONE" }
    "GET /api/v2/state-versions/{state_version_id}/download"               = { integration = "api", authorization_type = "NONE" }
    "GET /api/v2/state-version-outputs/{output_id}"                        = { integration = "api", authorization_type = "NONE" }
  }

  tfe_runs_routes = {
    "POST /api/v2/runs"                                   = { integration = "api", authorization_type = "NONE" }
    "GET /api/v2/runs/{run_id}"                           = { integration = "api", authorization_type = "NONE" }
    "GET /api/v2/runs/{run_id}/run-events"                = { integration = "api", authorization_type = "NONE" }
    "POST /api/v2/runs/{run_id}/actions/apply"            = { integration = "api", authorization_type = "NONE" }
    "POST /api/v2/runs/{run_id}/actions/discard"          = { integration = "api", authorization_type = "NONE" }
    "POST /api/v2/runs/{run_id}/actions/cancel"           = { integration = "api", authorization_type = "NONE" }
    "GET /api/v2/workspaces/{workspace_id}/runs"          = { integration = "api", authorization_type = "NONE" }
    "GET /api/v2/plans/{plan_id}"                         = { integration = "api", authorization_type = "NONE" }
    "GET /api/v2/plans/{plan_id}/logs/{token}"            = { integration = "api", authorization_type = "NONE" }
    "GET /api/v2/applies/{apply_id}"                      = { integration = "api", authorization_type = "NONE" }
    "GET /api/v2/applies/{apply_id}/logs/{token}"         = { integration = "api", authorization_type = "NONE" }
    "GET /api/v2/organizations/{organization}/runs/queue" = { integration = "api", authorization_type = "NONE" }
    "GET /api/v2/organizations/{organization}/capacity"   = { integration = "api", authorization_type = "NONE" }
  }

  tfe_policy_routes = {
    "GET /api/v2/organizations/{organization}/policy-sets"                = { integration = "api", authorization_type = "NONE" }
    "POST /api/v2/organizations/{organization}/policy-sets"               = { integration = "api", authorization_type = "NONE" }
    "GET /api/v2/policy-sets/{policy_set_id}"                             = { integration = "api", authorization_type = "NONE" }
    "PATCH /api/v2/policy-sets/{policy_set_id}"                           = { integration = "api", authorization_type = "NONE" }
    "DELETE /api/v2/policy-sets/{policy_set_id}"                          = { integration = "api", authorization_type = "NONE" }
    "POST /api/v2/policy-sets/{policy_set_id}/relationships/workspaces"   = { integration = "api", authorization_type = "NONE" }
    "DELETE /api/v2/policy-sets/{policy_set_id}/relationships/workspaces" = { integration = "api", authorization_type = "NONE" }
    "POST /api/v2/policy-sets/{policy_set_id}/relationships/projects"     = { integration = "api", authorization_type = "NONE" }
    "DELETE /api/v2/policy-sets/{policy_set_id}/relationships/projects"   = { integration = "api", authorization_type = "NONE" }
    "POST /api/v2/policy-sets/{policy_set_id}/versions"                   = { integration = "api", authorization_type = "NONE" }
    "GET /api/v2/policy-set-versions/{policy_set_version_id}"             = { integration = "api", authorization_type = "NONE" }
  }

  product_routes = merge(
    { for key, route in local.workspaces_routes : key => merge(route, { require_identity_jwt = true }) },
    {
      for key, route in local.runs_routes :
      key => try(route.authorization_type, null) == "NONE" ? route : merge(route, { require_identity_jwt = true })
    },
    {
      for key, route in local.github_routes :
      key => try(route.authorization_type, null) == "NONE" ? route : merge(route, { require_identity_jwt = true })
    },
    { for key, route in local.policies_routes : key => merge(route, { require_identity_jwt = true }) },
    {
      for key, route in local.registry_routes :
      key => try(route.authorization_type, null) == "NONE" ? route : merge(route, { require_identity_jwt = true })
    },
    local.terraform_login_routes,
    local.tfe_routes,
    local.tfe_runs_routes,
    local.tfe_policy_routes,
  )

  auth_anonymous_routes = {
    "GET /api/auth/.well-known/jwks.json" = {
      integration        = "api"
      authorization_type = "NONE"
    }
    "GET /api/auth/.well-known/openid-configuration" = {
      integration        = "api"
      authorization_type = "NONE"
    }
    "GET /api/auth/oauth/providers" = {
      integration        = "api"
      authorization_type = "NONE"
    }
  }

  auth_routes = merge(
    local.auth_anonymous_routes,
    {
      "GET /api/auth/health"      = { integration = "api" }
      "POST /api/auth/login"      = { integration = "api" }
      "POST /api/auth/register"   = { integration = "api" }
      "POST /api/auth/login/totp" = { integration = "api" }
      "POST /api/auth/refresh"    = { integration = "api" }
      "POST /api/auth/logout"     = { integration = "api" }
    },
    {
      "POST /api/auth/password" = {
        integration          = "api"
        require_identity_jwt = true
      }
      "POST /api/auth/logout-all" = {
        integration          = "api"
        require_identity_jwt = true
      }
      "GET /api/auth/sessions" = {
        integration          = "api"
        require_identity_jwt = true
      }
      "DELETE /api/auth/sessions/{family_id}" = {
        integration          = "api"
        require_identity_jwt = true
      }
      "POST /api/auth/sessions/revoke-others" = {
        integration          = "api"
        require_identity_jwt = true
      }
      "POST /api/auth/email/change" = {
        integration          = "api"
        require_identity_jwt = true
      }
      "POST /api/auth/email/change/confirm" = { integration = "api" }
      "POST /api/auth/step-up" = {
        integration          = "api"
        require_identity_jwt = true
      }
      "POST /api/auth/step-up/passkey/options" = {
        integration          = "api"
        require_identity_jwt = true
      }
      "POST /api/auth/totp/enrol" = {
        integration          = "api"
        require_identity_jwt = true
      }
      "POST /api/auth/totp/activate" = {
        integration          = "api"
        require_identity_jwt = true
      }
      "POST /api/auth/totp/disable" = {
        integration          = "api"
        require_identity_jwt = true
      }
      "POST /api/auth/recovery-codes" = {
        integration          = "api"
        require_identity_jwt = true
      }
      "GET /api/auth/passkeys/availability" = { integration = "api" }
    },
    local.passkeys_enabled ? {
      "POST /api/auth/login/passkey/options" = { integration = "api" }
      "POST /api/auth/login/passkey/verify"  = { integration = "api" }
      "POST /api/auth/passkeys/register/options" = {
        integration          = "api"
        require_identity_jwt = true
      }
      "POST /api/auth/passkeys/register/verify" = {
        integration          = "api"
        require_identity_jwt = true
      }
      "GET /api/auth/passkeys" = {
        integration          = "api"
        require_identity_jwt = true
      }
      "DELETE /api/auth/passkeys/{credential_id}" = {
        integration          = "api"
        require_identity_jwt = true
      }
      "PATCH /api/auth/passkeys/{credential_id}" = {
        integration          = "api"
        require_identity_jwt = true
      }
    } : {},
    var.device_login_enabled ? {
      "POST /api/auth/device/code"                = { integration = "api" }
      "POST /api/auth/device/token"               = { integration = "api" }
      "POST /api/auth/device/revoke"              = { integration = "api" }
      "GET /api/auth/device"                      = { integration = "api" }
      "POST /api/auth/device/approve"             = { integration = "api" }
      "GET /api/auth/device/grants"               = { integration = "api" }
      "DELETE /api/auth/device/grants/{grant_id}" = { integration = "api" }
    } : {},
    local.ephemeral_users_enabled ? {
      "POST /api/auth/e2e/users" = {
        integration          = "api"
        require_identity_jwt = true
      }
      "DELETE /api/auth/e2e/users/{user_id}" = {
        integration          = "api"
        require_identity_jwt = true
      }
      "POST /api/auth/e2e/users/sweep" = {
        integration          = "api"
        require_identity_jwt = true
      }
    } : {},
  )
}

module "api" {
  source  = "terraform.webbpulse.com/WebbPulse/platform-modules/aws//modules/http-api"
  version = "2.95.2"

  name = "${local.prefix}-api"

  integrations = local.lambda_api_routes_enabled ? {
    api = merge(module.lambda_api[0].http_api_integration, {
      lambda_permission_statement_id = "AllowAPIGatewayInvokeApi"
    })
  } : {}

  default_integration = null

  routes = local.lambda_api_routes_enabled ? merge(
    { "GET /health" = { integration = "api" } },
    local.product_routes,
    local.auth_routes,
  ) : {}

  throttling_burst_limit = 5000
  throttling_rate_limit  = 5500

  access_log_retention_days = 7

  access_log_format = {
    requestId               = "$context.requestId"
    requestTime             = "$context.requestTime"
    ip                      = "$context.identity.sourceIp"
    userAgent               = "$context.identity.userAgent"
    httpMethod              = "$context.httpMethod"
    routeKey                = "$context.routeKey"
    protocol                = "$context.protocol"
    status                  = "$context.status"
    responseLength          = "$context.responseLength"
    responseLatency         = "$context.responseLatency"
    integrationLatency      = "$context.integrationLatency"
    integrationStatus       = "$context.integrationStatus"
    integrationErrorMessage = "$context.integrationErrorMessage"
    authorizerError         = "$context.authorizer.error"
    jwtSub                  = "$context.authorizer.claims.sub"
    jwtSid                  = "$context.authorizer.claims.sid"
    lambdaSub               = "$context.authorizer.sub"
    lambdaSid               = "$context.authorizer.sid"
    authSource              = "$context.authorizer.auth_source"
    errorMessage            = "$context.error.message"
    errorType               = "$context.error.responseType"
  }

  lambda_permission_statement_id = "AllowAPIGatewayInvoke"

  cors_configuration = {
    allow_origins = split(",", local.cors_origins)
    allow_methods = ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]
    allow_headers = [
      "Accept",
      "Authorization",
      "Content-Type",
      "Origin",
      "X-Request-ID",
      "X-Retry-Attempt",
    ]
    allow_credentials = true
    max_age           = 86400
  }

  disable_execute_api_endpoint = local.custom_domains_enabled
  authorizer_id                = local.access_gate_authorizer_attached ? one(module.access_gate[*].http_api_authorizer_id) : null

  identity_jwt = local.identity_jwt_api_enforced && local.lambda_api_routes_enabled ? {
    issuer           = local.identity_issuer
    audience         = local.identity_audience
    mode             = var.identity_jwt_mode
    api_key_prefixes = local.identity_jwt_lambda_enforced ? [local.api_key_prefix] : []
  } : null

  domain_name     = local.custom_domains_enabled ? local.api_host : null
  certificate_arn = module.api_certificate.certificate_arn
}
