module "config" {
  source  = "terraform.webbpulse.com/WebbPulse/platform-modules/aws//modules/operator-config"
  version = "2.89.0"

  name_prefix = local.prefix
}
