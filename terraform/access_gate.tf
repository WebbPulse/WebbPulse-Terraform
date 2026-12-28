module "access_gate" {
  count = local.access_gate_count

  source  = "terraform.webbpulse.com/WebbPulse/platform-modules/aws//modules/staging-access-gate"
  version = "2.104.0"

  name          = local.access_gate_name
  cookie_domain = local.host
  site_host     = local.host
  session_hours = 168

  mfa_configuration = "ON"

  origin_verify_version = var.environment == "production" ? 1 : 2

  allowed_emails = local.access_gate_users

  http_api_id       = module.api.api_id
  http_api_attached = local.access_gate_enabled

  identity_jwt = local.identity_jwt_gate_enforced ? {
    issuer              = local.identity_issuer
    audience            = local.identity_audience
    audiences           = var.device_login_enabled ? [local.identity_audience, local.identity_device_audience] : null
    api_key_prefixes    = [local.api_key_prefix]
    signing_public_keys = module.identity.signing_public_keys_pem
  } : null

  identity_jwt_route_keys = local.identity_jwt_gate_enforced ? module.api.identity_jwt_route_keys : []
}

moved {
  from = module.staging_access_gate
  to   = module.access_gate
}
