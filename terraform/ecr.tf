module "registry" {
  source  = "terraform.webbpulse.com/WebbPulse/platform-modules/aws//modules/ecr-repository"
  version = "2.95.2"

  name_prefix = local.project

  keep_last_tagged_images = 3

  repositories = {
    workspaces = {
      force_delete = true
    }
    runs = {
      force_delete = true
    }
    github = {
      force_delete = true
    }
    registry = {
      force_delete = true
    }
    runner = {
      image_tag_mutability = "MUTABLE"
    }
  }
}
