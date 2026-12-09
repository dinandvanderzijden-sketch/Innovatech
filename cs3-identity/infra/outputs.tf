output "aws_region" {
  description = "Regio waarin de resources staan."
  value       = var.aws_region
}

output "identity_store_id" {
  description = "Identity Store-ID (leeg als Identity Center niet wordt beheerd)."
  value       = local.identity_store_id
}

output "identity_store_group_names" {
  description = "Aangemaakte Identity Center-groepen."
  value       = sort(keys(aws_identitystore_group.this))
}

output "cognito_user_pool_id" {
  description = "Cognito user pool-ID."
  value       = aws_cognito_user_pool.portal.id
}

output "cognito_client_id" {
  description = "Cognito app client-ID."
  value       = aws_cognito_user_pool_client.portal.id
}

output "cognito_client_secret" {
  description = "Cognito app client-secret (alleen als generate_secret aan staat)."
  value       = try(aws_cognito_user_pool_client.portal.client_secret, "")
  sensitive   = true
}

output "cognito_domain" {
  description = "Hosted UI-domein."
  value       = "https://${aws_cognito_user_pool_domain.portal.domain}.auth.${var.aws_region}.amazoncognito.com"
}

output "cognito_groups" {
  description = "Portaalgroepen in Cognito."
  value       = sort(keys(aws_cognito_user_group.portal))
}

output "audit_bucket" {
  description = "S3-bucket voor het audit-log (leeg als niet aangemaakt)."
  value       = try(aws_s3_bucket.audit[0].bucket, "")
}

output "lifecycle_role_arn" {
  description = "IAM-rol voor de lifecycle (EC2/Lambda)."
  value       = aws_iam_role.lifecycle.arn
}

output "lifecycle_policy_arn" {
  description = "IAM-policy met de least-privilege rechten."
  value       = aws_iam_policy.lifecycle.arn
}

output "lifecycle_instance_profile" {
  description = "Instance profile voor een EC2-runner."
  value       = aws_iam_instance_profile.lifecycle.name
}

output "ssm_parameter_prefix" {
  description = "SSM-pad met de configuratie."
  value       = local.parameter_prefix
}
