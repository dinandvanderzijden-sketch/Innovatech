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
  cognito_domain_prefix = split(".auth.", replace(local.identity_outputs.cognito_domain, "https://", ""))[0]
  cognito_pool_arn      = "arn:aws:cognito-idp:${var.aws_region}:${data.aws_caller_identity.current.account_id}:userpool/${local.cognito_pool_id}"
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

resource "random_password" "portal_demo" {
  count   = var.create_demo_portal_user ? 1 : 0
  length  = 20
  special = true
}

resource "aws_cognito_user" "demo" {
  count = var.create_demo_portal_user ? 1 : 0

  user_pool_id   = local.cognito_pool_id
  username       = var.portal_demo_email
  password       = random_password.portal_demo[0].result
  message_action = "SUPPRESS"

  attributes = {
    email          = var.portal_demo_email
    email_verified = "true"
  }
}

resource "aws_cognito_user_in_group" "demo" {
  count = var.create_demo_portal_user ? 1 : 0

  user_pool_id = local.cognito_pool_id
  username     = aws_cognito_user.demo[0].username
  group_name   = "portal-beheerder"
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

resource "aws_security_group_rule" "portal_db_ingress" {
  type                     = "ingress"
  description              = "Portaal naar de Aurora-webdatabase"
  from_port                = 5432
  to_port                  = 5432
  protocol                 = "tcp"
  security_group_id        = aws_security_group.web_db.id
  source_security_group_id = aws_security_group.portal.id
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
    type = "fixed-response"

    fixed_response {
      content_type = "text/plain"
      message_body = "CS3-portaal: gebruik een geldige route."
      status_code  = "404"
    }
  }
}

resource "aws_lb_listener_rule" "portal" {
  listener_arn = aws_lb_listener.portal.arn
  priority     = 10

  action {
    type  = "authenticate-cognito"
    order = 1

    authenticate_cognito {
      user_pool_arn              = local.cognito_pool_arn
      user_pool_client_id        = local.cognito_client_id
      user_pool_domain           = local.cognito_domain_prefix
      session_cookie_name        = "CS3PortalAuth"
      scope                      = "openid email profile"
      on_unauthenticated_request = "authenticate"
    }
  }

  action {
    type             = "forward"
    order            = 2
    target_group_arn = aws_lb_target_group.portal.arn
  }

  condition {
    path_pattern {
      values = ["/*"]
    }
  }
}

resource "aws_ecs_task_definition" "portal" {
  family                   = "${local.name}-portal"
  network_mode             = "awsvpc"
  requires_compatibilities = ["FARGATE"]
  cpu                      = 256
  memory                   = 512
  execution_role_arn       = aws_iam_role.ecs_execution.arn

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
        { name = "DB_HOST", value = aws_rds_cluster.web.endpoint },
        { name = "DB_PORT", value = "5432" },
        { name = "DB_NAME", value = "web" },
        { name = "SEED_DEMO", value = "true" },
        { name = "DEV_AUTH", value = "false" },
        { name = "CSRF_ENABLED", value = "true" },
      ]

      secrets = [
        { name = "DB_USER", valueFrom = "${aws_secretsmanager_secret.web_db.arn}:username::" },
        { name = "DB_PASSWORD", valueFrom = "${aws_secretsmanager_secret.web_db.arn}:password::" },
        { name = "SECRET_KEY", valueFrom = "${aws_secretsmanager_secret.portal_csrf.arn}:password::" },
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
    subnets          = [for k, v in local.platform_subnets : aws_subnet.platform[k].id if v.tier == "app"]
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
    aws_lb_listener_rule.portal,
    aws_iam_role_policy.ecs_execution_secrets,
  ]

  tags = { Name = "${local.name}-portal" }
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

output "portal_demo_user" {
  description = "Demo-gebruiker voor de Cognito-login."
  value       = var.create_demo_portal_user ? var.portal_demo_email : ""
}

output "portal_demo_password" {
  description = "Wachtwoord van de demo-gebruiker (alleen voor de demo)."
  value       = try(random_password.portal_demo[0].result, "")
  sensitive   = true
}

output "portal_target_group_arn" {
  description = "Target group van het portaal."
  value       = aws_lb_target_group.portal.arn
}
