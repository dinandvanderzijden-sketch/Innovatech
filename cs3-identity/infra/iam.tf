locals {
  audit_bucket_arn = try(aws_s3_bucket.audit[0].arn, "arn:aws:s3:::cs3-audit-not-created")
}

data "aws_iam_policy_document" "assume_lifecycle" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["ec2.amazonaws.com", "lambda.amazonaws.com"]
    }
  }
}

data "aws_iam_policy_document" "lifecycle" {
  statement {
    sid    = "ListIdentityCenterInstances"
    effect = "Allow"
    actions = [
      "sso:ListInstances",
    ]
    resources = ["*"]
  }

  statement {
    sid    = "IdentityStoreUsersAndGroups"
    effect = "Allow"
    actions = [
      "identitystore:GetUserId",
      "identitystore:CreateUser",
      "identitystore:DeleteUser",
      "identitystore:DescribeUser",
      "identitystore:GetGroupId",
      "identitystore:CreateGroup",
      "identitystore:DescribeGroup",
      "identitystore:ListGroupMembershipsForMember",
      "identitystore:CreateGroupMembership",
      "identitystore:DeleteGroupMembership",
    ]
    resources = ["*"]
  }

  statement {
    sid    = "PortalCognito"
    effect = "Allow"
    actions = [
      "cognito-idp:AdminGetUser",
      "cognito-idp:AdminCreateUser",
      "cognito-idp:ListUsers",
      "cognito-idp:AdminDeleteUser",
      "cognito-idp:AdminDisableUser",
      "cognito-idp:AdminEnableUser",
      "cognito-idp:AdminUserGlobalSignOut",
      "cognito-idp:AdminListGroupsForUser",
      "cognito-idp:AdminAddUserToGroup",
      "cognito-idp:AdminRemoveUserFromGroup",
      "cognito-idp:GetGroup",
      "cognito-idp:CreateGroup",
      "cognito-idp:ListGroups",
    ]
    resources = [aws_cognito_user_pool.portal.arn]
  }

  statement {
    sid    = "ReadConfiguration"
    effect = "Allow"
    actions = [
      "ssm:GetParameter",
      "ssm:GetParameters",
      "ssm:GetParametersByPath",
    ]
    resources = [
      "arn:aws:ssm:${var.aws_region}:${data.aws_caller_identity.current.account_id}:parameter/${var.project}/${var.environment}/*",
    ]
  }

  statement {
    sid       = "DecryptSecureParameters"
    effect    = "Allow"
    actions   = ["kms:Decrypt"]
    resources = ["arn:aws:kms:${var.aws_region}:${data.aws_caller_identity.current.account_id}:alias/aws/ssm"]
  }

  statement {
    sid    = "AuditBucketList"
    effect = "Allow"
    actions = [
      "s3:ListBucket",
      "s3:GetBucketLocation",
    ]
    resources = [local.audit_bucket_arn]
  }

  statement {
    sid    = "AuditObjects"
    effect = "Allow"
    actions = [
      "s3:GetObject",
      "s3:PutObject",
    ]
    resources = ["${local.audit_bucket_arn}/*"]
  }
}

resource "aws_iam_role" "lifecycle" {
  name               = "${local.name}-lifecycle"
  assume_role_policy = data.aws_iam_policy_document.assume_lifecycle.json
  description        = "Rol voor de CS3 identity lifecycle (EC2/Lambda)"
}

resource "aws_iam_policy" "lifecycle" {
  name        = "${local.name}-lifecycle"
  description = "Least-privilege rechten voor de CS3 identity lifecycle"
  policy      = data.aws_iam_policy_document.lifecycle.json
}

resource "aws_iam_role_policy_attachment" "lifecycle" {
  role       = aws_iam_role.lifecycle.name
  policy_arn = aws_iam_policy.lifecycle.arn
}

resource "aws_iam_instance_profile" "lifecycle" {
  name = "${local.name}-lifecycle"
  role = aws_iam_role.lifecycle.name
}
