data "aws_caller_identity" "current" {}
data "aws_region" "current" {}

locals {
  name = "${var.project}-${var.environment}"

  tags = merge(
    {
      Project     = var.project
      Environment = var.environment
      Owner       = var.owner
      ManagedBy   = "terraform"
      Component   = "identity-lifecycle"
    },
    var.extra_tags,
  )

  cognito_domain_prefix = var.cognito_domain_prefix != "" ? (
    var.cognito_domain_prefix
  ) : "cs3-${data.aws_caller_identity.current.account_id}"

  # De portal-groepen uit rollen.json. De namen moeten gelijk blijven.
  portal_groups = [
    "portal-developer",
    "portal-hr",
    "portal-beheerder",
    "portal-auditor",
  ]
}

data "aws_ssoadmin_instances" "this" {
  count = var.enable_identity_center ? 1 : 0
}

locals {
  identity_store_id = var.enable_identity_center ? tolist(
    data.aws_ssoadmin_instances.this[0].identity_store_ids
  )[0] : ""
}
