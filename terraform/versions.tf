terraform {
  required_version = ">= 1.11"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.46"
    }
    archive = {
      source  = "hashicorp/archive"
      version = "~> 2.8"
    }
    stripe = {
      source  = "stripe/stripe"
      version = "0.4.0"
    }
  }
}
