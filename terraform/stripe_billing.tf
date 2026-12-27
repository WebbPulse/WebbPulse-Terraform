variable "stripe_billing_enabled" {
  description = "Whether this root still reads the restricted Stripe Terraform key from the SecureString parameter named by stripe_api_key_parameter_name to configure the stripe provider. The Stripe catalog moved to the terraform/stripe root and its own apply-only workspace (TF-330); this root only needs the provider while its removed block forgets module.stripe_billing from state, and loses the read, the provider and this variable once staging has applied that. Production never managed Stripe, so it stays off there."
  type        = bool
  default     = false

  validation {
    condition     = !var.stripe_billing_enabled || var.environment != "production"
    error_message = "stripe_billing_enabled stays off in production: production never managed Stripe from this root, and the catalog now lives in terraform/stripe (TF-330)."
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

  stripe_api_key_parameter_name = coalesce(var.stripe_api_key_parameter_name, "/${local.prefix}/stripe/terraform-api-key")
}

ephemeral "aws_ssm_parameter" "stripe_api_key" {
  count = local.stripe_billing_count

  arn             = "arn:aws:ssm:${var.aws_region}:${data.aws_caller_identity.current.account_id}:parameter${local.stripe_api_key_parameter_name}"
  with_decryption = true
}

provider "stripe" {
  api_key = one(ephemeral.aws_ssm_parameter.stripe_api_key[*].value)
}

removed {
  from = aws_ssm_parameter.stripe_webhook_secret

  lifecycle {
    destroy = false
  }
}

removed {
  from = module.stripe_billing

  lifecycle {
    destroy = false
  }
}
