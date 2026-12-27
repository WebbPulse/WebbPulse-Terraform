terraform {
  required_version = ">= 1.10"

  required_providers {
    webbpulse = {
      source  = "staging.terraform.webbpulse.com/WebbPulse/webbpulse"
      version = "0.5.0"
    }
  }
}

variable "upstream_workspace_id" {
  type        = string
  description = "The workspace whose apply fires the trigger."
}

variable "downstream_workspace_id" {
  type        = string
  description = "The workspace a fired trigger queues a run on."
}

variable "watched_outputs" {
  type        = set(string)
  description = "The upstream outputs whose change fires the trigger."
}

provider "webbpulse" {}

resource "webbpulse_run_trigger" "this" {
  upstream_workspace_id   = var.upstream_workspace_id
  downstream_workspace_id = var.downstream_workspace_id
  watched_outputs         = var.watched_outputs
}

output "trigger_id" {
  value       = webbpulse_run_trigger.this.id
  description = "The trigger the run created."
}
