identity_jwt_mode = "gate"

access_gate       = true
access_gate_users = ["tylert2610@gmail.com", "tyler@webbpulse.com"]

oidc_issuer_enabled = true

lambda_api_enabled           = true
lambda_api_consumers_enabled = true
lambda_api_routes_enabled    = true

external_run_role_arns = [
  "arn:aws:iam::488386929690:role/WebbPulse-Platform-Terraform",
  "arn:aws:iam::488386929690:role/WebbPulse-Organization-Terraform",
  "arn:aws:iam::734702670403:role/CarModPicker-Terraform",
  "arn:aws:iam::748861776298:role/CarModPicker-staging-Terraform",
  "arn:aws:iam::036807648992:role/WebbPulse-Terraform",
  "arn:aws:iam::621554169154:role/WebbPulse-Portfolio-staging-Terraform",
  "arn:aws:iam::432410731887:role/WebbPulse-Artifacts-Terraform",
  "arn:aws:iam::897427573432:role/WebbPulse-Terraform-Terraform",
  "arn:aws:iam::870550636948:role/WebbPulse-Terraform-staging-Terraform",
  "arn:aws:iam::147741822161:role/Standupless-Terraform",
  "arn:aws:iam::212598081999:role/Standupless-staging-Terraform",
  "arn:aws:iam::832896310536:role/WebbPulse-Site-staging-Terraform",
  "arn:aws:iam::167557610890:role/WebbPulse-Site-Terraform",
  "arn:aws:iam::488386929690:role/WebbPulse-Platform-Terraform-Plan",
  "arn:aws:iam::488386929690:role/WebbPulse-Organization-Terraform-Plan",
  "arn:aws:iam::734702670403:role/CarModPicker-Terraform-Plan",
  "arn:aws:iam::748861776298:role/CarModPicker-staging-Terraform-Plan",
  "arn:aws:iam::036807648992:role/WebbPulse-Terraform-Plan",
  "arn:aws:iam::621554169154:role/WebbPulse-Portfolio-staging-Terraform-Plan",
  "arn:aws:iam::432410731887:role/WebbPulse-Artifacts-Terraform-Plan",
  "arn:aws:iam::897427573432:role/WebbPulse-Terraform-Terraform-Plan",
  "arn:aws:iam::870550636948:role/WebbPulse-Terraform-staging-Terraform-Plan",
  "arn:aws:iam::147741822161:role/Standupless-Terraform-Plan",
  "arn:aws:iam::212598081999:role/Standupless-staging-Terraform-Plan",
  "arn:aws:iam::832896310536:role/WebbPulse-Site-staging-Terraform-Plan",
  "arn:aws:iam::167557610890:role/WebbPulse-Site-Terraform-Plan",
  "arn:aws:iam::658652553960:role/Omnissiah-Terraform",
  "arn:aws:iam::658652553960:role/Omnissiah-Terraform-Plan",
  "arn:aws:iam::105223175157:role/Omnissiah-staging-Terraform",
  "arn:aws:iam::105223175157:role/Omnissiah-staging-Terraform-Plan",
  "arn:aws:iam::007773500034:role/WebbPulse-Mail-Terraform",
  "arn:aws:iam::007773500034:role/WebbPulse-Mail-Terraform-Plan",
  "arn:aws:iam::860922940110:role/Watchlamp-Terraform",
  "arn:aws:iam::860922940110:role/Watchlamp-Terraform-Plan",
  "arn:aws:iam::774098480052:role/Watchlamp-staging-Terraform",
  "arn:aws:iam::774098480052:role/Watchlamp-staging-Terraform-Plan",
  "arn:aws:iam::747730630105:role/Flagvane-Terraform",
  "arn:aws:iam::747730630105:role/Flagvane-Terraform-Plan",
  "arn:aws:iam::564612156413:role/Flagvane-staging-Terraform",
  "arn:aws:iam::564612156413:role/Flagvane-staging-Terraform-Plan",
  "arn:aws:iam::229844518062:role/Waxtrail-staging-Terraform",
  "arn:aws:iam::229844518062:role/Waxtrail-staging-Terraform-Plan",
  "arn:aws:iam::217411213310:role/Waxtrail-Terraform",
  "arn:aws:iam::217411213310:role/Waxtrail-Terraform-Plan",
  "arn:aws:iam::244525753875:role/Spanwake-Terraform",
  "arn:aws:iam::244525753875:role/Spanwake-Terraform-Plan",
  "arn:aws:iam::004170646619:role/Spanwake-staging-Terraform",
  "arn:aws:iam::004170646619:role/Spanwake-staging-Terraform-Plan",
  "arn:aws:iam::488386929690:role/WebbPulse-Platform-GitHub-Terraform",
  "arn:aws:iam::488386929690:role/WebbPulse-Platform-GitHub-Terraform-Plan",
  "arn:aws:iam::147741822161:role/Standupless-Stripe-Terraform",
  "arn:aws:iam::212598081999:role/Standupless-Stripe-staging-Terraform",
  "arn:aws:iam::870550636948:role/WebbPulse-Terraform-Stripe-staging-Terraform",
  "arn:aws:iam::748861776298:role/CarModPicker-Stripe-staging-Terraform",
]
