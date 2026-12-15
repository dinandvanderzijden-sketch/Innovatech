# ---------------------------------------------------------------- CS3 smoke-Lambda
# Draait T-01/T-02 end-to-end in de VPC (zelfde subnetten/SG als de lifecycle-
# Lambda). De Deploy-workflow roept deze Lambda na het uitrollen aan; het bewijs
# gaat naar de artifacts-bucket onder reports/cs3-smoke/.

resource "aws_cloudwatch_log_group" "cs3_smoke" {
  name              = "/aws/lambda/${local.name}-cs3-smoke"
  retention_in_days = 30
  tags              = { Name = "${local.name}-cs3-smoke", Component = "cs3-workflow" }
}

data "aws_iam_policy_document" "cs3_smoke_assume" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

data "aws_iam_policy_document" "cs3_smoke" {
  statement {
    sid       = "Logs"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.cs3_smoke.arn}:*"]
  }

  statement {
    sid       = "HrDatabaseSecret"
    actions   = ["secretsmanager:GetSecretValue"]
    resources = [aws_secretsmanager_secret.hr_db.arn]
  }

  statement {
    sid    = "VpcNetworkInterfaces"
    effect = "Allow"
    actions = [
      "ec2:CreateNetworkInterface",
      "ec2:DescribeNetworkInterfaces",
      "ec2:DeleteNetworkInterface",
      "ec2:AssignPrivateIpAddresses",
      "ec2:UnassignPrivateIpAddresses",
      "ec2:DescribeSubnets",
    ]
    resources = ["*"]
  }

  statement {
    sid       = "OutboxEvents"
    actions   = ["events:PutEvents"]
    resources = [aws_cloudwatch_event_bus.cs3_lifecycle.arn]
  }

  statement {
    sid = "CognitoCheckAndCleanup"
    actions = [
      "cognito-idp:AdminGetUser",
      "cognito-idp:AdminDeleteUser",
    ]
    resources = [
      "arn:aws:cognito-idp:${var.aws_region}:${data.aws_caller_identity.current.account_id}:userpool/${local.cognito_pool_id}",
    ]
  }

  statement {
    sid       = "StepFunctionsInspect"
    actions   = ["states:ListExecutions"]
    resources = [aws_sfn_state_machine.cs3_lifecycle.arn]
  }

  statement {
    sid = "WorkspaceCheckAndCleanup"
    actions = [
      "ec2:DescribeInstances",
      "ec2:TerminateInstances",
    ]
    resources = ["*"]
  }

  statement {
    sid       = "SmokeEvidence"
    actions   = ["s3:PutObject"]
    resources = ["${aws_s3_bucket.artifacts.arn}/reports/cs3-smoke/*"]
  }
}

resource "aws_iam_role" "cs3_smoke" {
  name               = "${local.name}-cs3-smoke"
  description        = "Rol voor de CS3 end-to-end smoke-Lambda"
  assume_role_policy = data.aws_iam_policy_document.cs3_smoke_assume.json
}

resource "aws_iam_role_policy" "cs3_smoke" {
  name   = "${local.name}-cs3-smoke"
  role   = aws_iam_role.cs3_smoke.id
  policy = data.aws_iam_policy_document.cs3_smoke.json
}

resource "aws_lambda_function" "cs3_smoke" {
  function_name = "${local.name}-cs3-smoke"
  description   = "End-to-end smoke test T-01/T-02 voor de CS3 lifecycle"
  role          = aws_iam_role.cs3_smoke.arn
  runtime       = "python3.12"
  handler       = "smoke.handler"
  filename      = data.archive_file.cs3_lifecycle.output_path
  timeout       = 900
  memory_size   = 256

  source_code_hash = data.archive_file.cs3_lifecycle.output_base64sha256

  vpc_config {
    subnet_ids         = [for k, v in local.platform_subnets : aws_subnet.platform[k].id if v.tier == "data"]
    security_group_ids = [aws_security_group.cs3_lifecycle.id]
  }

  environment {
    variables = {
      HR_DB_HOST        = aws_rds_cluster.hr.endpoint
      HR_DB_PORT        = "5432"
      HR_DB_NAME        = "hr"
      HR_SECRET_ARN     = aws_secretsmanager_secret.hr_db.arn
      STATE_MACHINE_ARN = aws_sfn_state_machine.cs3_lifecycle.arn
      EVENT_BUS_NAME    = aws_cloudwatch_event_bus.cs3_lifecycle.name
      ARTIFACTS_BUCKET  = aws_s3_bucket.artifacts.bucket
      COGNITO_POOL_ID   = local.cognito_pool_id
    }
  }

  depends_on = [
    aws_iam_role_policy.cs3_smoke,
    aws_cloudwatch_log_group.cs3_smoke,
    aws_vpc_endpoint.s3_platform,
  ]

  tags = { Name = "${local.name}-cs3-smoke", Component = "cs3-workflow" }
}

output "cs3_smoke_lambda_name" {
  description = "Naam van de CS3 smoke-Lambda."
  value       = aws_lambda_function.cs3_smoke.function_name
}
