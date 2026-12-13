variable "platform_role_arns_enabled" {
  description = "Whether the vending role also trusts the run and plan roles WebbPulse-Platform publishes in its terraform_role_arns output: every entry on production, and on staging only entries whose environment is staging, since prod and shared accounts (management, artifacts, mail) are run from the production plane alone. Needs this workspace's run API token (run_api_token_scopes with workspaces:read) and WebbPulse-Platform sharing its state with this workspace. Off, the provider is configured with inert values and never called, and only external_run_role_arns are trusted beside the <prefix>-workspace-* roles."
  type        = bool
  default     = false
}

variable "platform_workspace_id" {
  description = "Workspace id of WebbPulse-Platform on the production control plane, whose terraform_role_arns output lists every workspace's run and plan role. An id rather than a name, because a run API token is bound to its own workspace and can only read a sharing workspace's outputs by id."
  type        = string
  default     = "ws-01M3KGVRVXB0QFH87TN0RJGZ6F"

  validation {
    condition     = can(regex("^ws-[0-9A-Z]{26}$", var.platform_workspace_id))
    error_message = "platform_workspace_id must be a control plane workspace id of the form ws-<26 character ULID>."
  }
}

provider "webbpulse" {
  host  = var.platform_role_arns_enabled ? null : "https://platform-role-arns-disabled.invalid"
  token = var.platform_role_arns_enabled ? null : "platform-role-arns-disabled"
}

data "webbpulse_workspace_outputs" "platform" {
  count = var.platform_role_arns_enabled ? 1 : 0

  workspace_id = var.platform_workspace_id

  lifecycle {
    postcondition {
      condition = alltrue(flatten([
        for role in values(try(self.values.terraform_role_arns, {})) : [
          for arn in compact([role.run, try(role.plan, null)]) : can(regex("^arn:aws:iam::[0-9]{12}:role/[A-Za-z0-9+=,.@_/-]+$", arn))
        ]
      ]))
      error_message = "WebbPulse-Platform's terraform_role_arns must hold exact IAM role ARNs of the form arn:aws:iam::<12 digit account id>:role/<name>, with no wildcards."
    }
  }
}

locals {
  platform_terraform_roles = try(data.webbpulse_workspace_outputs.platform[0].values.terraform_role_arns, {})

  platform_run_role_arns = flatten([
    for role in values(local.platform_terraform_roles) : compact([role.run, try(role.plan, null)])
    if var.environment == "production" || role.environment == "staging"
  ])

  trusted_external_run_role_arns = distinct(concat(var.external_run_role_arns, local.platform_run_role_arns))
}
