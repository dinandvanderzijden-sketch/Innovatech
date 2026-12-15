# ---------------------------------------------------------------- CS3 portaal
# Het portaal draait op de bestaande ECS/ALB-stack van CS2. Daarmee is het
# bereikbaar via de interne ALB en dezelfde Aurora-webdatabase. De ALB doet
# de OIDC-login via de Cognito-pool uit de CS3 identity-stack.

data "terraform_remote_state" "identity" {
  backend = "s3"

  config = {
    bucket = "cs2-dev-tfstate-491799435972"
    key    = "cs3/dev/identity/terraform.tfstate"
    region = var.aws_region
  }
}

locals {
  identity_outputs      = data.terraform_remote_state.identity.outputs
  cognito_pool_id       = local.identity_outputs.cognito_user_pool_id
  cognito_client_id     = local.identity_outputs.cognito_client_id
  cognito_client_secret = local.identity_outputs.cognito_client_secret
  cognito_domain        = local.identity_outputs.cognito_domain
}

resource "random_password" "portal_csrf" {
  length  = 48
  special = false
}

resource "aws_secretsmanager_secret" "portal_csrf" {
  name                    = "${local.name}/portal-csrf"
  recovery_window_in_days = 0
}

resource "aws_secretsmanager_secret_version" "portal_csrf" {
  secret_id     = aws_secretsmanager_secret.portal_csrf.id
  secret_string = jsonencode({ password = random_password.portal_csrf.result })
}

resource "aws_secretsmanager_secret" "portal_oidc" {
  name                    = "${local.name}/portal-oidc"
  recovery_window_in_days = 0
}

resource "aws_secretsmanager_secret_version" "portal_oidc" {
  secret_id     = aws_secretsmanager_secret.portal_oidc.id
  secret_string = jsonencode({ client_secret = local.cognito_client_secret })
}

# Gedeeld token voor de on-prem import-API (ontwerp 4.12). De on-prem HR-bron
# krijgt dit token en gebruikt alleen POST /api/v1/import/employees.
resource "random_password" "portal_import" {
  length  = 40
  special = false
}

resource "aws_secretsmanager_secret" "portal_import" {
  name                    = "${local.name}/portal-import-token"
  recovery_window_in_days = 0
}

resource "aws_secretsmanager_secret_version" "portal_import" {
  secret_id     = aws_secretsmanager_secret.portal_import.id
  secret_string = jsonencode({ token = random_password.portal_import.result })
}

# Taakrol van het portaal: alleen EventBridge (outbox) en de S3-auditspiegel.
data "aws_iam_policy_document" "portal_task_assume" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["ecs-tasks.amazonaws.com"]
    }
  }
}

data "aws_iam_policy_document" "portal_task" {
  statement {
    sid       = "OutboxEvents"
    actions   = ["events:PutEvents"]
    resources = [aws_cloudwatch_event_bus.cs3_lifecycle.arn, "arn:aws:events:${var.aws_region}:${data.aws_caller_identity.current.account_id}:event-bus/*"]
  }

  statement {
    sid       = "AuditBucketMirror"
    actions   = ["s3:PutObject"]
    resources = ["arn:aws:s3:::${local.identity_outputs.audit_bucket}/audit/*"]
  }
}

resource "aws_iam_role" "portal_task" {
  name               = "${local.name}-portal-task"
  description        = "Taakrol van het CS3 self-service portaal"
  assume_role_policy = data.aws_iam_policy_document.portal_task_assume.json
}

resource "aws_iam_role_policy" "portal_task" {
  name   = "${local.name}-portal-task"
  role   = aws_iam_role.portal_task.id
  policy = data.aws_iam_policy_document.portal_task.json
}

resource "aws_ecr_repository" "portal" {
  name                 = "${local.name}-portal"
  image_tag_mutability = "MUTABLE"
  force_delete         = true

  image_scanning_configuration {
    scan_on_push = true
  }

  tags = { Name = "${local.name}-portal" }
}

resource "aws_ecr_lifecycle_policy" "portal" {
  repository = aws_ecr_repository.portal.name

  policy = jsonencode({
    rules = [{
      rulePriority = 1
      description  = "Bewaar de laatste 10 portal-images"
      selection = {
        tagStatus   = "any"
        countType   = "imageCountMoreThan"
        countNumber = 10
      }
      action = { type = "expire" }
    }]
  })
}

resource "aws_cloudwatch_log_group" "portal" {
  name              = "/aws/ecs/${local.name}-portal"
  retention_in_days = 30
}

resource "aws_security_group" "portal" {
  name        = "${local.name}-portal"
  description = "CS3 self-service portaal op ECS Fargate"
  vpc_id      = aws_vpc.platform.id

  ingress {
    description     = "HTTP vanaf de interne ALB"
    from_port       = 8000
    to_port         = 8000
    protocol        = "tcp"
    security_groups = [aws_security_group.alb.id]
  }

  egress {
    description = "Uitgaand voor database en AWS"
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }

  tags = { Name = "${local.name}-portal" }
}

resource "aws_security_group_rule" "portal_alb_ingress" {
  type              = "ingress"
  description       = "Portaal-listener op 8081"
  from_port         = 8081
  to_port           = 8081
  protocol          = "tcp"
  security_group_id = aws_security_group.alb.id
  cidr_blocks       = [var.platform_vpc_cidr]
}

resource "aws_security_group_rule" "portal_alb_onprem" {
  count = length(var.cs3_onprem_import_allowed_cidrs)

  type              = "ingress"
  description       = "On-prem HR-bron naar de import-API op de interne ALB"
  from_port         = 8081
  to_port           = 8081
  protocol          = "tcp"
  security_group_id = aws_security_group.alb.id
  cidr_blocks       = var.cs3_onprem_import_allowed_cidrs
}

resource "aws_lb_target_group" "portal" {
  name        = "${local.name}-portal"
  port        = 8000
  protocol    = "HTTP"
  vpc_id      = aws_vpc.platform.id
  target_type = "ip"

  health_check {
    enabled             = true
    path                = "/healthz"
    protocol            = "HTTP"
    matcher             = "200"
    interval            = 30
    timeout             = 5
    healthy_threshold   = 2
    unhealthy_threshold = 3
  }

  deregistration_delay = 30

  tags = { Name = "${local.name}-portal" }
}

resource "aws_lb_listener" "portal" {
  load_balancer_arn = aws_lb.soar.arn
  port              = 8081
  protocol          = "HTTP"

  default_action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.portal.arn
  }
}

resource "aws_ecs_task_definition" "portal" {
  family                   = "${local.name}-portal"
  network_mode             = "awsvpc"
  requires_compatibilities = ["FARGATE"]
  cpu                      = 256
  memory                   = 512
  execution_role_arn       = aws_iam_role.ecs_execution.arn
  task_role_arn            = aws_iam_role.portal_task.arn

  container_definitions = jsonencode([
    {
      name      = "portal"
      image     = "${aws_ecr_repository.portal.repository_url}:latest"
      essential = true

      portMappings = [{
        containerPort = 8000
        protocol      = "tcp"
      }]

      environment = [
        { name = "AWS_REGION", value = var.aws_region },
        { name = "DB_HOST", value = aws_rds_cluster.hr.endpoint },
        { name = "DB_PORT", value = "5432" },
        { name = "DB_NAME", value = "hr" },
        { name = "SEED_DEMO", value = "true" },
        { name = "DEV_AUTH", value = "false" },
        { name = "CSRF_ENABLED", value = "true" },
        { name = "COGNITO_DOMAIN", value = local.cognito_domain },
        { name = "COGNITO_CLIENT_ID", value = local.cognito_client_id },
        { name = "COGNITO_REDIRECT_URI", value = "http://localhost:8081/oauth2/idpresponse" },
        { name = "EVENT_BUS_NAME", value = aws_cloudwatch_event_bus.cs3_lifecycle.name },
        { name = "AUDIT_BUCKET", value = local.identity_outputs.audit_bucket },
      ]

      secrets = [
        { name = "DB_USER", valueFrom = "${aws_secretsmanager_secret.hr_db.arn}:username::" },
        { name = "DB_PASSWORD", valueFrom = "${aws_secretsmanager_secret.hr_db.arn}:password::" },
        { name = "SECRET_KEY", valueFrom = "${aws_secretsmanager_secret.portal_csrf.arn}:password::" },
        { name = "COGNITO_CLIENT_SECRET", valueFrom = "${aws_secretsmanager_secret.portal_oidc.arn}:client_secret::" },
        { name = "IMPORT_API_TOKEN", valueFrom = "${aws_secretsmanager_secret.portal_import.arn}:token::" },
      ]

      logConfiguration = {
        logDriver = "awslogs"
        options = {
          "awslogs-group"         = aws_cloudwatch_log_group.portal.name
          "awslogs-region"        = var.aws_region
          "awslogs-stream-prefix" = "portal"
        }
      }
    }
  ])

  tags = { Name = "${local.name}-portal" }
}

resource "aws_ecs_service" "portal" {
  name            = "${local.name}-portal"
  cluster         = aws_ecs_cluster.soar.id
  task_definition = aws_ecs_task_definition.portal.arn
  # 0 tijdens de eerste apply: de image bestaat dan nog niet. De workflow
  # schaalt de service na het pushen van de image naar 1.
  desired_count                     = 0
  launch_type                       = "FARGATE"
  wait_for_steady_state             = false
  health_check_grace_period_seconds = 60

  platform_version = "LATEST"
  propagate_tags   = "SERVICE"

  network_configuration {
    # De data-subnetten zijn dezelfde subnetten als de Aurora-webdatabase.
    # Daarmee is de database-route gegarandeerd lokaal; de ALB zit in dezelfde VPC.
    subnets          = [for k, v in local.platform_subnets : aws_subnet.platform[k].id if v.tier == "data"]
    security_groups  = [aws_security_group.portal.id]
    assign_public_ip = false
  }

  load_balancer {
    target_group_arn = aws_lb_target_group.portal.arn
    container_name   = "portal"
    container_port   = 8000
  }

  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }

  depends_on = [
    aws_lb_listener.portal,
    aws_iam_role_policy.ecs_execution_secrets,
    aws_iam_role_policy.portal_task,
  ]

  tags = { Name = "${local.name}-portal" }
}

output "cognito_user_pool_id" {
  description = "Cognito user pool van de CS3 identity-stack (voor de smoke test)."
  value       = local.cognito_pool_id
}

output "portal_url" {
  description = "Interne URL van het portaal (ALB-listener 8081)."
  value       = "http://${aws_lb.soar.dns_name}:8081"
}

output "portal_ecr_repository_url" {
  description = "ECR-repository voor de portaalimage."
  value       = aws_ecr_repository.portal.repository_url
}

output "portal_ecs_cluster_name" {
  description = "ECS-cluster waarin het portaal draait."
  value       = aws_ecs_cluster.soar.name
}

output "portal_ecs_service_name" {
  description = "ECS-service van het portaal."
  value       = aws_ecs_service.portal.name
}

output "portal_target_group_arn" {
  description = "Target group van het portaal."
  value       = aws_lb_target_group.portal.arn
}
