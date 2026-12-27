module "runner_repository" {
  source  = "terraform.webbpulse.com/WebbPulse/platform-modules/aws//modules/ecr-repository"
  version = "2.95.2"

  name_prefix = local.project

  keep_last_tagged_images = 3

  repositories = {
    runner = {
      image_tag_mutability = "MUTABLE"
    }
  }
}

moved {
  from = module.registry.aws_ecr_repository.this["runner"]
  to   = module.runner_repository.aws_ecr_repository.this["runner"]
}

moved {
  from = module.registry.aws_ecr_lifecycle_policy.this["runner"]
  to   = module.runner_repository.aws_ecr_lifecycle_policy.this["runner"]
}

removed {
  from = module.registry

  lifecycle {
    destroy = false
  }
}
