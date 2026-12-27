module "state" {
  source  = "terraform.webbpulse.com/WebbPulse/platform-modules/aws//modules/s3-bucket"
  version = "2.95.2"

  bucket = "${local.prefix}-state"

  create_kms_key      = true
  kms_key_description = "Encrypts Terraform state objects in ${local.prefix}-state"
  kms_key_alias       = "${local.prefix}-state"

  lifecycle_rules = {
    expire-noncurrent-state = {
      noncurrent_version_expiration_days     = 365
      newer_noncurrent_versions              = 10
      abort_incomplete_multipart_upload_days = 7
    }
  }
}

module "artifacts" {
  source  = "terraform.webbpulse.com/WebbPulse/platform-modules/aws//modules/s3-bucket"
  version = "2.95.2"

  bucket = "${local.prefix}-artifacts"

  kms_key_arn = module.state.kms_key_arn

  enable_eventbridge_notifications = true

  lifecycle_rules = {
    expire-configs = {
      prefix                                 = "configs/"
      expiration_days                        = var.artifact_retention_days
      noncurrent_version_expiration_days     = 7
      abort_incomplete_multipart_upload_days = 7
    }
    expire-runs = {
      prefix                                 = "runs/"
      expiration_days                        = var.artifact_retention_days
      noncurrent_version_expiration_days     = 7
      abort_incomplete_multipart_upload_days = 7
    }
    expire-ingest = {
      prefix                                 = "ingest/"
      expiration_days                        = 3
      noncurrent_version_expiration_days     = 1
      abort_incomplete_multipart_upload_days = 1
    }
    expire-replaced-policy-bundles = {
      prefix                                 = "policy-sets/"
      noncurrent_version_expiration_days     = var.policy_bundle_noncurrent_retention_days
      abort_incomplete_multipart_upload_days = 1
    }
  }

  cors_rules = [
    {
      allowed_methods = ["PUT"]
      allowed_origins = [local.cors_origins]
      allowed_headers = ["*"]
      expose_headers  = ["ETag"]
      max_age_seconds = 3000
    },
  ]
}

module "provider_mirror" {
  source  = "terraform.webbpulse.com/WebbPulse/platform-modules/aws//modules/s3-bucket"
  version = "2.95.2"

  bucket = "${local.prefix}-provider-mirror"

  versioning_status = "Suspended"
  force_destroy     = true

  lifecycle_rules = {
    expire-providers = {
      prefix                                 = "providers/"
      expiration_days                        = var.provider_mirror_retention_days
      noncurrent_version_expiration_days     = 1
      abort_incomplete_multipart_upload_days = 1
    }
    expire-engines = {
      prefix                                 = "engines/"
      expiration_days                        = var.provider_mirror_retention_days
      noncurrent_version_expiration_days     = 1
      abort_incomplete_multipart_upload_days = 1
    }
  }
}
