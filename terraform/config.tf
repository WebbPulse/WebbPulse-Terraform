module "config" {
  source  = "terraform.webbpulse.com/WebbPulse/platform-modules/aws//modules/operator-config"
  version = "2.95.2"

  name_prefix = local.prefix
}
