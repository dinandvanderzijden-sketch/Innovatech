resource "aws_identitystore_group" "this" {
  for_each = var.enable_identity_center && var.manage_identity_store_groups ? var.identity_store_groups : {}

  identity_store_id = local.identity_store_id
  display_name      = each.key
  description       = each.value
}
