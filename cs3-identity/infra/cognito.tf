resource "aws_cognito_user_pool" "portal" {
  name                = "${local.name}-portal"
  username_attributes = ["email"]
  mfa_configuration   = var.cognito_mfa

  dynamic "software_token_mfa_configuration" {
    for_each = var.cognito_mfa == "OFF" ? [] : [1]
    content {
      enabled = true
    }
  }

  password_policy {
    minimum_length                   = 12
    require_lowercase                = true
    require_numbers                  = true
    require_symbols                  = true
    require_uppercase                = true
    temporary_password_validity_days = 7
  }

  admin_create_user_config {
    allow_admin_create_user_only = true
  }

  account_recovery_setting {
    recovery_mechanism {
      name     = "verified_email"
      priority = 1
    }
  }

  deletion_protection = "INACTIVE"
}

resource "aws_cognito_user_pool_domain" "portal" {
  domain       = local.cognito_domain_prefix
  user_pool_id = aws_cognito_user_pool.portal.id
}

resource "aws_cognito_user_pool_client" "portal" {
  name         = "${local.name}-portal-client"
  user_pool_id = aws_cognito_user_pool.portal.id

  generate_secret                      = var.cognito_generate_secret
  allowed_oauth_flows_user_pool_client = true
  allowed_oauth_flows                  = ["code"]
  allowed_oauth_scopes                 = ["openid", "email", "profile"]
  callback_urls                        = var.cognito_callback_urls
  logout_urls                          = var.cognito_logout_urls
  supported_identity_providers         = ["COGNITO"]
  prevent_user_existence_errors        = "ENABLED"
}

resource "aws_cognito_user_group" "portal" {
  for_each = toset(local.portal_groups)

  name         = each.value
  user_pool_id = aws_cognito_user_pool.portal.id
  description  = "Portaalrol ${each.value}"
  precedence   = 10
}
