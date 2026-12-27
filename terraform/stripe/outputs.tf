output "stripe_billing" {
  description = "WebbPulse Terraform's Stripe ids for the app's settings: account, product, price lookup keys, meter event names, the webhook signing secret's parameter and the portal configuration."
  value = {
    stripe_account_id             = module.stripe_billing.stripe_account_id
    product_ids                   = module.stripe_billing.product_ids
    price_lookup_keys             = module.stripe_billing.price_lookup_keys
    meter_event_names             = module.stripe_billing.meter_event_names
    webhook_secret_parameter_name = var.webhook_secret_parameter_name
    portal_configuration_id       = module.stripe_billing.portal_configuration_id
  }
}
