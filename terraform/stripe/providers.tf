provider "aws" {
  region = var.aws_region
}

data "aws_caller_identity" "current" {}

ephemeral "aws_ssm_parameter" "stripe_api_key" {
  arn             = "arn:aws:ssm:${var.aws_region}:${data.aws_caller_identity.current.account_id}:parameter${var.stripe_api_key_parameter_name}"
  with_decryption = true
}

provider "stripe" {
  api_key = ephemeral.aws_ssm_parameter.stripe_api_key.value
}
