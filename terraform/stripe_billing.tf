variable "stripe_billing_enabled" {
  description = "Declare WebbPulse Terraform's Stripe catalog, meters, webhook endpoint and customer portal through the shared stripe-billing module. Needs the Terraform restricted key in the SecureString parameter named by stripe_api_key_parameter_name first: the stripe provider reads it with an ephemeral resource, so a missing parameter fails the plan. Off by default and in production until the Stripe account is activated (OWN-6) and the staging flow passes."
  type        = bool
  default     = false

  validation {
    condition     = !var.stripe_billing_enabled || var.environment != "production"
    error_message = "stripe_billing_enabled stays off in production until the Stripe account is activated (OWN-6) and the staging checkout flow passes (TF-267). Lift this validation in the PR that turns production on."
  }
}

variable "stripe_account_id" {
  description = "WebbPulse Terraform's own Stripe account in the WebbPulse organization. The restricted key decides the account the provider writes to; this id labels every object and is exported for the app."
  type        = string
  default     = "acct_1UkxiFIV3VQOJFSQ"

  validation {
    condition     = can(regex("^acct_[A-Za-z0-9]{8,32}$", var.stripe_account_id))
    error_message = "stripe_account_id must be a Stripe account id such as acct_1UkxiFIV3VQOJFSQ."
  }
}

variable "stripe_api_key_parameter_name" {
  description = "Name of the SSM SecureString parameter holding the Stripe restricted key the stripe provider authenticates with: test mode on staging, live mode on production. Put out of band through stdin from the WebbPulse Terraform 1Password vault, never by Terraform. Null names it /<prefix>/stripe/terraform-api-key."
  type        = string
  default     = null

  validation {
    condition     = var.stripe_api_key_parameter_name == null || can(regex("^/[A-Za-z0-9_./-]{1,1010}$", coalesce(var.stripe_api_key_parameter_name, "/x")))
    error_message = "stripe_api_key_parameter_name must be an absolute SSM parameter name such as /webbpulse-terraform-staging/stripe/terraform-api-key."
  }
}

locals {
  stripe_billing_count = var.stripe_billing_enabled ? 1 : 0

  stripe_live_mode = var.environment == "production"

  stripe_api_key_parameter_name        = coalesce(var.stripe_api_key_parameter_name, "/${local.prefix}/stripe/terraform-api-key")
  stripe_webhook_secret_parameter_name = "/${local.prefix}/stripe/webhook-signing-secret"
  stripe_webhook_url                   = "${trimsuffix(local.api_url, "/")}/api/v1/billing/stripe/webhook"

  stripe_plan = {
    base_cents_per_month             = 2000
    included_resources               = 500
    concurrent_runs                  = 2
    seats                            = 5
    overage_cents_per_resource_month = 10
    hours_per_billed_resource_month  = 730
    longest_month_hours              = 744
  }

  stripe_included_resource_hours = local.stripe_plan.included_resources * local.stripe_plan.longest_month_hours

  stripe_overage_cents_per_resource_hour = format("%.12f", local.stripe_plan.overage_cents_per_resource_month / local.stripe_plan.hours_per_billed_resource_month)

  stripe_products = {
    plan = {
      name        = "WebbPulse Terraform"
      description = "Hosted Terraform control plane: remote state, plans and applies on managed runners, and VCS-driven workspaces."
      tax_code    = "txcd_10103001"
      url         = "https://${local.host}"
      marketing_features = [
        "${local.stripe_plan.included_resources} resources under management included",
        "${local.stripe_plan.concurrent_runs} concurrent runs",
        "${local.stripe_plan.seats} seats",
        "$0.10 per additional resource per month, billed by the hour",
      ]
      metadata = {
        included_resources = tostring(local.stripe_plan.included_resources)
        concurrent_runs    = tostring(local.stripe_plan.concurrent_runs)
        seats              = tostring(local.stripe_plan.seats)
      }
    }
  }

  stripe_meters = {
    resource_hours = {
      display_name = "Resources under management (resource-hours)"
      event_name   = "webbpulse_terraform_resource_hours"
    }
    runs = {
      display_name = "Runs"
      event_name   = "webbpulse_terraform_runs"
    }
    run_minutes = {
      display_name = "Run minutes"
      event_name   = "webbpulse_terraform_run_minutes"
    }
  }

  stripe_prices = {
    plan_monthly = {
      product     = "plan"
      nickname    = "WebbPulse Terraform monthly"
      lookup_key  = "tf_plan_monthly"
      unit_amount = local.stripe_plan.base_cents_per_month
      recurring   = { interval = "month" }
    }
    resource_hours_overage = {
      product    = "plan"
      nickname   = "Resources under management above ${local.stripe_plan.included_resources}"
      lookup_key = "tf_resource_hours_overage"
      tiers_mode = "graduated"
      tiers = [
        { up_to = tostring(local.stripe_included_resource_hours), unit_amount = 0 },
        { up_to = "inf", unit_amount_decimal = local.stripe_overage_cents_per_resource_hour },
      ]
      recurring = { interval = "month", meter = "resource_hours" }
    }
  }

  stripe_portal = {
    headline             = "Manage your WebbPulse Terraform subscription"
    privacy_policy_url   = "https://${local.host}/privacy"
    terms_of_service_url = "https://${local.host}/terms"
    default_return_url   = "https://${local.host}/settings/billing"
  }
}

ephemeral "aws_ssm_parameter" "stripe_api_key" {
  count = local.stripe_billing_count

  arn             = "arn:aws:ssm:${var.aws_region}:${data.aws_caller_identity.current.account_id}:parameter${local.stripe_api_key_parameter_name}"
  with_decryption = true
}

provider "stripe" {
  api_key = one(ephemeral.aws_ssm_parameter.stripe_api_key[*].value)
}

resource "aws_ssm_parameter" "stripe_webhook_secret" {
  count = local.stripe_billing_count

  name        = local.stripe_webhook_secret_parameter_name
  description = "Stripe webhook signing secret for ${local.prefix}. Written by the stripe-billing module from the endpoint's create response; Terraform seeds a placeholder and this resource ignores the value."
  type        = "SecureString"
  tier        = "Standard"
  key_id      = "alias/aws/ssm"
  value       = "set-by-stripe-billing"

  lifecycle {
    ignore_changes = [value]
  }
}

module "stripe_billing" {
  source  = "terraform.webbpulse.com/WebbPulse/platform-modules/aws//modules/stripe-billing"
  version = "~> 2.60"
  count   = local.stripe_billing_count

  product           = "tf"
  environment       = local.env_slug
  stripe_account_id = var.stripe_account_id
  live_mode         = local.stripe_live_mode

  stripe_webhook_url                   = local.stripe_webhook_url
  stripe_webhook_secret_parameter_name = aws_ssm_parameter.stripe_webhook_secret[0].name

  products = local.stripe_products
  meters   = local.stripe_meters
  prices   = local.stripe_prices
  portal   = local.stripe_portal
}

output "stripe_billing" {
  description = "WebbPulse Terraform's Stripe ids for the app's settings: account, product, price lookup keys, meter event names, webhook endpoint, the signing secret's parameter and the portal configuration. Null while stripe_billing_enabled is false."
  value = var.stripe_billing_enabled ? {
    stripe_account_id             = module.stripe_billing[0].stripe_account_id
    product_ids                   = module.stripe_billing[0].product_ids
    price_lookup_keys             = module.stripe_billing[0].price_lookup_keys
    meter_event_names             = module.stripe_billing[0].meter_event_names
    webhook_endpoint_id           = module.stripe_billing[0].webhook_endpoint_id
    webhook_secret_parameter_name = module.stripe_billing[0].webhook_secret_parameter_name
    portal_configuration_id       = module.stripe_billing[0].portal_configuration_id
  } : null
}
