locals {
  env_slug = var.environment == "production" ? "prod" : "staging"

  live_mode = var.environment == "production"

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
      url         = "https://${var.host}"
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
    privacy_policy_url   = "https://${var.host}/privacy"
    terms_of_service_url = "https://${var.host}/terms"
    default_return_url   = "https://${var.host}/settings/billing"
  }
}

module "stripe_billing" {
  source  = "terraform.webbpulse.com/WebbPulse/platform-modules/aws//modules/stripe-billing"
  version = "2.95.2"

  product           = "tf"
  environment       = local.env_slug
  stripe_account_id = var.stripe_account_id
  live_mode         = local.live_mode

  products = local.stripe_products
  meters   = local.stripe_meters
  prices   = local.stripe_prices
  portal   = local.stripe_portal
}

import {
  for_each = var.imported_product_ids

  to = module.stripe_billing.stripe_product.this[each.key]
  id = each.value
}

import {
  for_each = var.imported_meter_ids

  to = module.stripe_billing.stripe_billing_meter.this[each.key]
  id = each.value
}

import {
  for_each = var.imported_price_ids

  to = module.stripe_billing.stripe_price.this[each.key]
  id = each.value
}

import {
  for_each = var.imported_portal_configuration_id == null ? {} : { portal_configuration = var.imported_portal_configuration_id }

  to = module.stripe_billing.stripe_billing_portal_configuration.this[0]
  id = each.value
}
