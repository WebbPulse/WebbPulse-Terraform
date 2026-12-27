variable "environment" {
  description = "Which environment this workspace manages: staging (WebbPulse Terraform's test-mode Stripe account) or production (live mode). It picks the environment label and live_mode the stripe-billing module checks every object against; the key the provider reads decides which account is written to. Production is refused until the Stripe account is activated (OWN-6) and the staging checkout flow passes (TF-267)."
  type        = string

  validation {
    condition     = contains(["staging", "production"], var.environment)
    error_message = "environment must be staging or production."
  }

  validation {
    condition     = var.environment != "production"
    error_message = "The production Stripe catalog stays off until the Stripe account is activated (OWN-6) and the staging checkout flow passes (TF-267). Lift this validation in the PR that adds env/production.tfvars."
  }
}

variable "aws_region" {
  description = "AWS region holding the SSM parameter with the Stripe Terraform key. The AWS provider is used for nothing but that one read and the caller identity that builds its ARN."
  type        = string
  default     = "us-west-2"

  validation {
    condition     = can(regex("^[a-z]{2}(-[a-z]+)+-[0-9]$", var.aws_region))
    error_message = "aws_region must be an AWS region name such as us-west-2."
  }
}

variable "host" {
  description = "The control plane's public host for this environment, for example staging.terraform.webbpulse.com. The product URL and the customer portal's privacy, terms and return links are built on it."
  type        = string

  validation {
    condition     = can(regex("^([a-z0-9]([a-z0-9-]*[a-z0-9])?\\.)+[a-z]{2,}$", var.host))
    error_message = "host must be a lowercase DNS name such as staging.terraform.webbpulse.com, with no scheme or path."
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
  description = "Full name of the SecureString SSM parameter, in the workspace's AWS account, holding the restricted Stripe key the stripe provider authenticates with, for example /webbpulse-terraform-staging/stripe/terraform-api-key. Put out of band through stdin from the WebbPulse Terraform 1Password vault, never by Terraform. The provider reads it through an ephemeral resource, so the key never reaches state or a plan, and this workspace's run role is the only Terraform role allowed to read it."
  type        = string

  validation {
    condition     = can(regex("^/[A-Za-z0-9_.-]+(/[A-Za-z0-9_.-]+)*$", var.stripe_api_key_parameter_name))
    error_message = "stripe_api_key_parameter_name must be a full SSM parameter name starting with a slash, such as /webbpulse-terraform-staging/stripe/terraform-api-key."
  }
}

variable "webhook_secret_parameter_name" {
  description = "Full name of the SecureString SSM parameter holding the Stripe webhook signing secret, for example /webbpulse-terraform-staging/stripe/webhook-signing-secret. It is registered in the Stripe dashboard and stored out of band; Terraform only reports the name in the stripe_billing output and never reads it."
  type        = string

  validation {
    condition     = can(regex("^/[A-Za-z0-9_.-]+(/[A-Za-z0-9_.-]+)*$", var.webhook_secret_parameter_name))
    error_message = "webhook_secret_parameter_name must be a full SSM parameter name starting with a slash, such as /webbpulse-terraform-staging/stripe/webhook-signing-secret."
  }
}

variable "imported_product_ids" {
  description = "Existing Stripe product ids to adopt into state, keyed by the product key each one becomes, for example { plan = \"prod_VmuoEnsmLz75ni\" }. Empty imports none. An import of an object already in state is a no-op, so the ids can stay after the first apply."
  type        = map(string)
  default     = {}

  validation {
    condition     = alltrue([for id in values(var.imported_product_ids) : can(regex("^prod_[A-Za-z0-9]+$", id))])
    error_message = "imported_product_ids values must be Stripe product ids such as prod_VmuoEnsmLz75ni."
  }
}

variable "imported_meter_ids" {
  description = "Existing Stripe billing meter ids to adopt into state, keyed by the meter key each one becomes, for example { runs = \"mtr_test_...\" }. Empty imports none. Stripe cannot delete a meter, only deactivate it, so a meter that exists must be imported rather than created again under the same event name."
  type        = map(string)
  default     = {}

  validation {
    condition     = alltrue([for id in values(var.imported_meter_ids) : can(regex("^mtr_[A-Za-z0-9_]+$", id))])
    error_message = "imported_meter_ids values must be Stripe billing meter ids such as mtr_test_61Vuivys4YNriAloe41IV3VQOJFSQ05w."
  }
}

variable "imported_price_ids" {
  description = "Existing Stripe price ids to adopt into state, keyed by the price key each one becomes, for example { plan_monthly = \"price_1UlKycIV3VQOJFSQS3rRj4g9\" }. Empty imports none."
  type        = map(string)
  default     = {}

  validation {
    condition     = alltrue([for id in values(var.imported_price_ids) : can(regex("^price_[A-Za-z0-9]+$", id))])
    error_message = "imported_price_ids values must be Stripe price ids such as price_1UlKycIV3VQOJFSQS3rRj4g9."
  }
}

variable "imported_portal_configuration_id" {
  description = "Existing Stripe customer portal configuration id to adopt into state, for example bpc_1UlKydIV3VQOJFSQ5I3ut4ut, or null to import none."
  type        = string
  default     = null

  validation {
    condition     = var.imported_portal_configuration_id == null || can(regex("^bpc_[A-Za-z0-9]+$", coalesce(var.imported_portal_configuration_id, "bpc_x")))
    error_message = "imported_portal_configuration_id must be a Stripe portal configuration id such as bpc_1UlKydIV3VQOJFSQ5I3ut4ut, or null."
  }
}
