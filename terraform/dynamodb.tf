locals {
  dynamodb_tables = {
    workspaces = {
      hash_key = "workspace_id"
      attributes = [
        { name = "workspace_id", type = "S" },
        { name = "name", type = "S" },
        { name = "vcs_repo_key", type = "S" },
        { name = "vcs_repository_id", type = "S" },
      ]
      global_secondary_indexes = [
        { name = "by_name", hash_key = "name", projection_type = "ALL" },
        { name = "by_vcs_repo", hash_key = "vcs_repo_key", projection_type = "ALL" },
        { name = "by_vcs_repository_id", hash_key = "vcs_repository_id", projection_type = "ALL" },
      ]
    }

    projects = {
      hash_key = "project_id"
      attributes = [
        { name = "project_id", type = "S" },
        { name = "name_key", type = "S" },
      ]
      global_secondary_indexes = [
        { name = "by_name", hash_key = "name_key", projection_type = "ALL" },
      ]
    }

    runs = {
      hash_key = "run_id"
      attributes = [
        { name = "run_id", type = "S" },
        { name = "workspace_id", type = "S" },
        { name = "created_at", type = "S" },
        { name = "collection", type = "S" },
      ]
      global_secondary_indexes = [
        { name = "by_workspace", hash_key = "workspace_id", range_key = "created_at", projection_type = "ALL" },
        { name = "by_recency", hash_key = "collection", range_key = "run_id", projection_type = "ALL" },
      ]
      stream_view_type = "NEW_AND_OLD_IMAGES"
    }

    variables = {
      hash_key  = "workspace_id"
      range_key = "key"
      attributes = [
        { name = "workspace_id", type = "S" },
        { name = "key", type = "S" },
      ]
    }

    "config-versions" = {
      hash_key = "config_version_id"
      attributes = [
        { name = "config_version_id", type = "S" },
        { name = "workspace_id", type = "S" },
        { name = "created_at", type = "S" },
      ]
      global_secondary_indexes = [
        { name = "by_workspace", hash_key = "workspace_id", range_key = "created_at", projection_type = "ALL" },
      ]
    }

    "vcs-uploads" = {
      hash_key = "upload_id"
      attributes = [
        { name = "upload_id", type = "S" },
      ]
      ttl_attribute          = "expires_at"
      point_in_time_recovery = false
    }

    users = {
      hash_key = "id"
      attributes = [
        { name = "id", type = "S" },
        { name = "email_lower", type = "S" },
      ]
      global_secondary_indexes = [
        { name = "email_lower-index", hash_key = "email_lower", projection_type = "ALL" },
      ]
      stream_view_type = "KEYS_ONLY"
    }

    registry = {
      hash_key      = "pk"
      range_key     = "sk"
      ttl_attribute = "expires_at"
      attributes = [
        { name = "pk", type = "S" },
        { name = "sk", type = "S" },
      ]
    }

    github = {
      hash_key      = "pk"
      range_key     = "sk"
      ttl_attribute = "expires_at"
      attributes = [
        { name = "pk", type = "S" },
        { name = "sk", type = "S" },
      ]
    }

    "notification-configurations" = {
      hash_key  = "workspace_id"
      range_key = "notification_id"
      attributes = [
        { name = "workspace_id", type = "S" },
        { name = "notification_id", type = "S" },
      ]
    }

    "policy-sets" = {
      hash_key  = "pk"
      range_key = "sk"
      attributes = [
        { name = "pk", type = "S" },
        { name = "sk", type = "S" },
        { name = "policy_set_version_id", type = "S" },
      ]
      global_secondary_indexes = [
        { name = "by_version", hash_key = "policy_set_version_id", projection_type = "ALL" },
      ]
    }

    "rate-limits" = {
      hash_key = "pk"
      attributes = [
        { name = "pk", type = "S" },
      ]
      ttl_attribute          = "expires_at"
      point_in_time_recovery = false
    }
    audit = {
      hash_key      = "tenant_id"
      range_key     = "event_id"
      ttl_attribute = "expires_at"
      attributes = [
        { name = "tenant_id", type = "S" },
        { name = "event_id", type = "S" },
        { name = "target_key", type = "S" },
      ]
      global_secondary_indexes = [
        { name = "target_key-event_id-index", hash_key = "target_key", range_key = "event_id", projection_type = "ALL" },
      ]
      stream_view_type = local.security_alerts_enabled ? "NEW_IMAGE" : null
    }
  }
}

module "dynamodb" {
  source  = "terraform.webbpulse.com/WebbPulse/platform-modules/aws//modules/dynamodb-tables"
  version = "2.95.2"

  name_prefix = local.prefix
  tables      = local.dynamodb_tables

  point_in_time_recovery = true
  deletion_protection    = var.environment == "production"
}
