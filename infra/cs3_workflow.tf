# ---------------------------------------------------------------- CS3 lifecycle-workflow
# Het portaal schrijft een aanvraag + outbox-job weg. EventBridge start de
# Step Functions-workflow; één Lambda voert de stappen uit (ontwerp 4.4).
# De Lambda gebruikt de RDS Data API voor de Aurora HR-database.

data "archive_file" "cs3_lifecycle" {
  type        = "zip"
  source_dir  = "${path.module}/../cs3-workflow/lambda"
  output_path = "${path.module}/build/cs3-lifecycle.zip"
}

resource "aws_cloudwatch_log_group" "cs3_lifecycle" {
  name              = "/aws/lambda/${local.name}-cs3-lifecycle"
  retention_in_days = 30
  tags              = { Name = "${local.name}-cs3-lifecycle", Component = "cs3-workflow" }
}

resource "aws_security_group" "cs3_lifecycle" {
  name        = "${local.name}-cs3-lifecycle"
  description = "CS3 lifecycle-Lambda's: HTTPS naar AWS-API's via NAT en PostgreSQL naar de HR-database"
  vpc_id      = aws_vpc.platform.id

  egress {
    description = "HTTPS naar AWS APIs (Cognito, EC2, SSM, S3, SNS, SQS, EventBridge, Secrets Manager)"
    from_port   = 443
    to_port     = 443
    protocol    = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
  }

  egress {
    description = "PostgreSQL naar de CS3 HR-database"
    from_port   = 5432
    to_port     = 5432
    protocol    = "tcp"
    cidr_blocks = [for k, v in local.platform_subnets : v.cidr if v.tier == "data"]
  }

  tags = { Name = "${local.name}-cs3-lifecycle", Component = "cs3-workflow" }
}

resource "aws_sqs_queue" "cs3_lifecycle_dlq" {
  name                       = "${local.name}-cs3-lifecycle-dlq"
  message_retention_seconds  = 1209600
  visibility_timeout_seconds = 60
  sqs_managed_sse_enabled    = true
  tags                       = { Name = "${local.name}-cs3-lifecycle-dlq", Component = "cs3-workflow" }
}

resource "aws_cloudwatch_event_bus" "cs3_lifecycle" {
  name = "${local.name}-cs3-lifecycle"
  tags = { Name = "${local.name}-cs3-lifecycle", Component = "cs3-workflow" }
}

# ---------------------------------------------------------------- rechten
data "aws_iam_policy_document" "cs3_lifecycle_assume" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

data "aws_iam_policy_document" "cs3_lifecycle" {
  statement {
    sid       = "Logs"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.cs3_lifecycle.arn}:*"]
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
    sid    = "CognitoAccountsAndGroups"
    effect = "Allow"
    actions = [
      "cognito-idp:AdminGetUser",
      "cognito-idp:AdminCreateUser",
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
      "cognito-idp:ListUsers",
    ]
    resources = [
      "arn:aws:cognito-idp:${var.aws_region}:${data.aws_caller_identity.current.account_id}:userpool/${local.cognito_pool_id}",
    ]
  }

  statement {
    sid    = "WorkspaceInstances"
    effect = "Allow"
    actions = [
      "ec2:RunInstances",
      "ec2:CreateTags",
      "ec2:DescribeInstances",
      "ec2:DescribeImages",
      "ec2:StopInstances",
      "ec2:StartInstances",
    ]
    resources = ["*"]
  }

  statement {
    sid       = "PassWorkspaceRole"
    actions   = ["iam:PassRole"]
    resources = [aws_iam_role.cs3_workspace.arn]

    condition {
      test     = "StringEquals"
      variable = "iam:PassedToService"
      values   = ["ec2.amazonaws.com"]
    }
  }

  statement {
    sid    = "ConfigureWorkspaceViaSsm"
    effect = "Allow"
    actions = [
      "ssm:SendCommand",
      "ssm:DescribeInstanceInformation",
      "ssm:GetCommandInvocation",
    ]
    resources = ["*"]
  }

  statement {
    sid       = "AuditBucketMirror"
    actions   = ["s3:PutObject"]
    resources = ["arn:aws:s3:::${local.identity_outputs.audit_bucket}/audit/*"]
  }

  statement {
    sid       = "AlertsAndDlq"
    actions   = ["sns:Publish"]
    resources = [aws_sns_topic.alerts.arn]
  }

  statement {
    sid       = "LifecycleDlq"
    actions   = ["sqs:SendMessage"]
    resources = [aws_sqs_queue.cs3_lifecycle_dlq.arn]
  }

  statement {
    sid       = "OutboxEvents"
    actions   = ["events:PutEvents"]
    resources = [aws_cloudwatch_event_bus.cs3_lifecycle.arn]
  }
}

resource "aws_iam_role" "cs3_lifecycle" {
  name               = "${local.name}-cs3-lifecycle"
  description        = "Rol voor de CS3 lifecycle-workflow (Step Functions-stappen)"
  assume_role_policy = data.aws_iam_policy_document.cs3_lifecycle_assume.json
}

resource "aws_iam_role_policy" "cs3_lifecycle" {
  name   = "${local.name}-cs3-lifecycle"
  role   = aws_iam_role.cs3_lifecycle.id
  policy = data.aws_iam_policy_document.cs3_lifecycle.json
}

# ---------------------------------------------------------------- Lambda
resource "aws_lambda_function" "cs3_lifecycle" {
  function_name = "${local.name}-cs3-lifecycle"
  description   = "CS3 employee lifecycle: join/leave stappen, audit, outbox en werkplek-scheduler"
  role          = aws_iam_role.cs3_lifecycle.arn
  runtime       = "python3.12"
  handler       = "handler.handler"
  filename      = data.archive_file.cs3_lifecycle.output_path
  timeout       = 120
  memory_size   = 256

  source_code_hash = data.archive_file.cs3_lifecycle.output_base64sha256

  vpc_config {
    subnet_ids         = [for k, v in local.platform_subnets : aws_subnet.platform[k].id if v.tier == "data"]
    security_group_ids = [aws_security_group.cs3_lifecycle.id]
  }

  environment {
    variables = {
      HR_DB_HOST                  = aws_rds_cluster.hr.endpoint
      HR_DB_PORT                  = "5432"
      HR_DB_NAME                  = "hr"
      HR_SECRET_ARN               = aws_secretsmanager_secret.hr_db.arn
      COGNITO_POOL_ID             = local.cognito_pool_id
      AUDIT_BUCKET                = local.identity_outputs.audit_bucket
      AUDIT_PREFIX                = "audit/"
      EVENT_BUS_NAME              = aws_cloudwatch_event_bus.cs3_lifecycle.name
      SNS_TOPIC_ARN               = aws_sns_topic.alerts.arn
      DLQ_URL                     = aws_sqs_queue.cs3_lifecycle_dlq.url
      WORKSPACE_AMI_ID            = data.aws_ami.al2023.id
      WORKSPACE_SUBNET_ID         = aws_subnet.workload_workspace["workspace-a"].id
      WORKSPACE_SECURITY_GROUP_ID = aws_security_group.cs3_workspace.id
      WORKSPACE_INSTANCE_PROFILE  = aws_iam_instance_profile.cs3_workspace.name
      WORKSPACE_INSTANCE_TYPE     = var.cs3_workspace_instance_type
      WORKSPACE_NAME_PREFIX       = "cs3"
      WORKSPACE_STOP_WAIT_SECONDS = "15"
      SSM_WAIT_SECONDS            = "25"
      PROJECT                     = var.project
      ENVIRONMENT                 = var.environment
    }
  }

  depends_on = [
    aws_iam_role_policy.cs3_lifecycle,
    aws_cloudwatch_log_group.cs3_lifecycle,
    aws_vpc_endpoint.s3_platform,
  ]

  tags = { Name = "${local.name}-cs3-lifecycle", Component = "cs3-workflow" }
}

# ---------------------------------------------------------------- Step Functions
data "aws_iam_policy_document" "cs3_states_assume" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["states.amazonaws.com"]
    }
  }
}

data "aws_iam_policy_document" "cs3_states" {
  statement {
    sid       = "InvokeLifecycleLambda"
    actions   = ["lambda:InvokeFunction"]
    resources = [aws_lambda_function.cs3_lifecycle.arn, "${aws_lambda_function.cs3_lifecycle.arn}:*"]
  }
}

resource "aws_iam_role" "cs3_states" {
  name               = "${local.name}-cs3-states"
  description        = "Rol voor de CS3 lifecycle-statemachine"
  assume_role_policy = data.aws_iam_policy_document.cs3_states_assume.json
}

resource "aws_iam_role_policy" "cs3_states" {
  name   = "${local.name}-cs3-states"
  role   = aws_iam_role.cs3_states.id
  policy = data.aws_iam_policy_document.cs3_states.json
}

resource "aws_sfn_state_machine" "cs3_lifecycle" {
  name     = "${local.name}-cs3-lifecycle"
  role_arn = aws_iam_role.cs3_states.arn
  type     = "STANDARD"

  definition = templatefile("${path.module}/templates/cs3_lifecycle.asl.json", {
    lambda_arn = aws_lambda_function.cs3_lifecycle.arn
  })

  tags = { Name = "${local.name}-cs3-lifecycle", Component = "cs3-workflow" }
}

# ---------------------------------------------------------------- EventBridge
data "aws_iam_policy_document" "cs3_events_assume" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["events.amazonaws.com"]
    }
  }
}

data "aws_iam_policy_document" "cs3_events_start" {
  statement {
    sid       = "StartLifecycleWorkflow"
    actions   = ["states:StartExecution"]
    resources = [aws_sfn_state_machine.cs3_lifecycle.arn]
  }
}

resource "aws_iam_role" "cs3_events" {
  name               = "${local.name}-cs3-events"
  description        = "Rol voor EventBridge om de lifecycle-workflow te starten"
  assume_role_policy = data.aws_iam_policy_document.cs3_events_assume.json
}

resource "aws_iam_role_policy" "cs3_events" {
  name   = "${local.name}-cs3-events"
  role   = aws_iam_role.cs3_events.id
  policy = data.aws_iam_policy_document.cs3_events_start.json
}

resource "aws_cloudwatch_event_rule" "cs3_lifecycle_requested" {
  name           = "${local.name}-cs3-lifecycle-requested"
  description    = "Start de CS3 lifecycle-workflow bij een portaal/outbox-aanvraag"
  event_bus_name = aws_cloudwatch_event_bus.cs3_lifecycle.name

  event_pattern = jsonencode({
    source      = ["cs3.portal"]
    detail-type = ["LifecycleRequested"]
  })
}

resource "aws_cloudwatch_event_target" "cs3_lifecycle_requested" {
  rule           = aws_cloudwatch_event_rule.cs3_lifecycle_requested.name
  event_bus_name = aws_cloudwatch_event_bus.cs3_lifecycle.name
  target_id      = "cs3-lifecycle-state-machine"
  arn            = aws_sfn_state_machine.cs3_lifecycle.arn
  role_arn       = aws_iam_role.cs3_events.arn

  input_transformer {
    input_paths = {
      employee_id    = "$.detail.employee_id"
      job_id         = "$.detail.job_id"
      correlation_id = "$.detail.correlation_id"
      kind           = "$.detail.kind"
    }
    input_template = "{\"employee_id\":\"<employee_id>\",\"job_id\":\"<job_id>\",\"correlation_id\":\"<correlation_id>\",\"kind\":\"<kind>\"}"
  }
}

resource "aws_cloudwatch_event_rule" "cs3_outbox" {
  name                = "${local.name}-cs3-outbox"
  description         = "Publiceert openstaande outbox-jobs naar EventBridge (fallback naast directe portal-publicatie)"
  schedule_expression = "rate(1 minute)"
}

resource "aws_cloudwatch_event_target" "cs3_outbox" {
  rule      = aws_cloudwatch_event_rule.cs3_outbox.name
  target_id = "cs3-lifecycle-outbox"
  arn       = aws_lambda_function.cs3_lifecycle.arn
  input     = jsonencode({ action = "publish_outbox" })
}

resource "aws_lambda_permission" "cs3_outbox" {
  statement_id  = "AllowEventBridgeOutbox"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.cs3_lifecycle.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.cs3_outbox.arn
}

resource "aws_cloudwatch_event_rule" "cs3_workspace_stop" {
  name                = "${local.name}-cs3-workspace-stop"
  description         = "Stopt rolgebonden werkplekken buiten werktijd (18:00 UTC)"
  schedule_expression = "cron(0 18 ? * MON-FRI *)"
}

resource "aws_cloudwatch_event_target" "cs3_workspace_stop" {
  rule      = aws_cloudwatch_event_rule.cs3_workspace_stop.name
  target_id = "cs3-workspace-stop"
  arn       = aws_lambda_function.cs3_lifecycle.arn
  input     = jsonencode({ action = "stop_workspaces" })
}

resource "aws_lambda_permission" "cs3_workspace_stop" {
  statement_id  = "AllowEventBridgeWorkspaceStop"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.cs3_lifecycle.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.cs3_workspace_stop.arn
}

resource "aws_cloudwatch_event_rule" "cs3_workspace_start" {
  name                = "${local.name}-cs3-workspace-start"
  description         = "Start rolgebonden werkplekken op werktijden (07:00 UTC)"
  schedule_expression = "cron(0 7 ? * MON-FRI *)"
}

resource "aws_cloudwatch_event_target" "cs3_workspace_start" {
  rule      = aws_cloudwatch_event_rule.cs3_workspace_start.name
  target_id = "cs3-workspace-start"
  arn       = aws_lambda_function.cs3_lifecycle.arn
  input     = jsonencode({ action = "start_workspaces" })
}

resource "aws_lambda_permission" "cs3_workspace_start" {
  statement_id  = "AllowEventBridgeWorkspaceStart"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.cs3_lifecycle.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.cs3_workspace_start.arn
}

# ---------------------------------------------------------------- monitoring
resource "aws_cloudwatch_metric_alarm" "cs3_lifecycle_dlq" {
  alarm_name          = "${local.name}-cs3-lifecycle-dlq"
  alarm_description   = "Er staat een mislukte lifecycle-uitvoering in de DLQ"
  namespace           = "AWS/SQS"
  metric_name         = "ApproximateNumberOfMessagesVisible"
  statistic           = "Maximum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"

  dimensions = {
    QueueName = aws_sqs_queue.cs3_lifecycle_dlq.name
  }
}

resource "aws_cloudwatch_metric_alarm" "cs3_lifecycle_failed" {
  alarm_name          = "${local.name}-cs3-lifecycle-failed"
  alarm_description   = "Een CS3 lifecycle-workflow is mislukt"
  namespace           = "AWS/States"
  metric_name         = "ExecutionsFailed"
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"

  dimensions = {
    StateMachineArn = aws_sfn_state_machine.cs3_lifecycle.arn
  }
}

output "cs3_lifecycle_lambda_name" {
  description = "Naam van de lifecycle-Lambda."
  value       = aws_lambda_function.cs3_lifecycle.function_name
}

output "cs3_lifecycle_state_machine_arn" {
  description = "ARN van de Step Functions-statemachine."
  value       = aws_sfn_state_machine.cs3_lifecycle.arn
}

output "cs3_lifecycle_event_bus" {
  description = "Naam van de EventBridge-bus voor lifecycle-aanvragen."
  value       = aws_cloudwatch_event_bus.cs3_lifecycle.name
}

output "cs3_lifecycle_dlq_url" {
  description = "URL van de DLQ voor mislukte lifecycle-uitvoeringen."
  value       = aws_sqs_queue.cs3_lifecycle_dlq.url
}
