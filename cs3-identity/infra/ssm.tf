locals {
  parameter_prefix = "/${var.project}/${var.environment}/identity"
}

resource "aws_ssm_parameter" "cognito_user_pool_id" {
  name  = "${local.parameter_prefix}/cognito_user_pool_id"
  type  = "String"
  value = aws_cognito_user_pool.portal.id
}

resource "aws_ssm_parameter" "cognito_client_id" {
  name  = "${local.parameter_prefix}/cognito_client_id"
  type  = "String"
  value = aws_cognito_user_pool_client.portal.id
}

resource "aws_ssm_parameter" "cognito_domain" {
  name  = "${local.parameter_prefix}/cognito_domain"
  type  = "String"
  value = "https://${aws_cognito_user_pool_domain.portal.domain}.auth.${var.aws_region}.amazoncognito.com"
}

resource "aws_ssm_parameter" "aws_region" {
  name  = "${local.parameter_prefix}/aws_region"
  type  = "String"
  value = var.aws_region
}

resource "aws_ssm_parameter" "identity_store_id" {
  count = var.enable_identity_center ? 1 : 0

  name  = "${local.parameter_prefix}/identity_store_id"
  type  = "String"
  value = local.identity_store_id
}

resource "aws_ssm_parameter" "cognito_client_secret" {
  count = var.cognito_generate_secret ? 1 : 0

  name  = "${local.parameter_prefix}/cognito_client_secret"
  type  = "SecureString"
  value = aws_cognito_user_pool_client.portal.client_secret
}

resource "aws_ssm_parameter" "audit_bucket" {
  count = var.create_audit_bucket ? 1 : 0

  name  = "${local.parameter_prefix}/audit_bucket"
  type  = "String"
  value = aws_s3_bucket.audit[0].bucket
}
