# ---------------------------------------------------------------- CS3 HR-database
# Eigen Aurora PostgreSQL Serverless v2-cluster voor de HR-data (ontwerp 4.7)
# in de Workload-VPC. Het portaal en de workflow zijn de enige toegangen; de
# werkplek-subnetten staan niet in de Security Group en kunnen er dus niet bij.
# De RDS Data API staat aan zodat de Step Functions-Lambda's zonder
# database-driver of VPC-koppeling bij dezelfde database kunnen.

resource "random_password" "hr_db" {
  length  = 32
  special = false
}

resource "aws_secretsmanager_secret" "hr_db" {
  name                    = "${local.name}/hr-db"
  recovery_window_in_days = 0
}

resource "aws_secretsmanager_secret_version" "hr_db" {
  secret_id = aws_secretsmanager_secret.hr_db.id
  secret_string = jsonencode({
    username = "hr_admin"
    password = random_password.hr_db.result
  })
}

resource "aws_db_subnet_group" "hr" {
  name       = "${local.name}-hr"
  subnet_ids = [for k, v in local.workload_data_subnets : aws_subnet.workload_data[k].id]

  tags = { Name = "${local.name}-hr" }
}

resource "aws_security_group" "hr_db" {
  name        = "${local.name}-hr-db"
  description = "Aurora PostgreSQL voor CS3 HR-data (alleen portaal en beheer)"
  vpc_id      = aws_vpc.workload.id

  ingress {
    description = "Portaal-subnetten (Platform-VPC via TGW)"
    from_port   = 5432
    to_port     = 5432
    protocol    = "tcp"
    cidr_blocks = [for k, v in local.platform_subnets : v.cidr if v.tier == "data"]
  }

  ingress {
    description = "psql vanaf de runner (beheer)"
    from_port   = 5432
    to_port     = 5432
    protocol    = "tcp"
    cidr_blocks = ["${local.runner_private_ip}/32"]
  }

  egress {
    description = "Standaard uitgaand verkeer"
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }

  tags = { Name = "${local.name}-hr-db" }
}

resource "aws_rds_cluster" "hr" {
  cluster_identifier = "${local.name}-hr-aurora"
  engine             = "aurora-postgresql"
  database_name      = "hr"
  master_username    = "hr_admin"
  master_password    = random_password.hr_db.result

  db_subnet_group_name   = aws_db_subnet_group.hr.name
  vpc_security_group_ids = [aws_security_group.hr_db.id]

  storage_encrypted       = true
  backup_retention_period = 7
  skip_final_snapshot     = true
  deletion_protection     = false
  copy_tags_to_snapshot   = true
  apply_immediately       = true
  enable_http_endpoint    = true

  serverlessv2_scaling_configuration {
    min_capacity = var.aurora_min_acu
    max_capacity = var.aurora_max_acu
  }

  tags = {
    Name      = "${local.name}-hr-aurora"
    Component = "cs3-hr-database"
  }
}

# Twee instanties in twee Availability Zones (Multi-AZ, ontwerp 4.7).
resource "aws_rds_cluster_instance" "hr" {
  count = 2

  identifier         = "${local.name}-hr-aurora-${count.index + 1}"
  cluster_identifier = aws_rds_cluster.hr.id
  instance_class     = "db.serverless"
  engine             = aws_rds_cluster.hr.engine
  engine_version     = aws_rds_cluster.hr.engine_version
  availability_zone  = local.azs[count.index % length(local.azs)]
  promotion_tier     = count.index

  tags = {
    Name      = "${local.name}-hr-aurora-${count.index + 1}"
    Component = "cs3-hr-database"
  }
}

# De RDS-endpointnaam staat in een private hosted zone van de Workload-VPC.
# Associeer die zone ook met de Platform-VPC, zodat het portaal (via de TGW)
# dezelfde private naam naar het private IP van de HR-database laat wijzen.
resource "aws_route53_zone_association" "hr_db_platform" {
  zone_id = aws_rds_cluster.hr.hosted_zone_id
  vpc_id  = aws_vpc.platform.id
}

output "hr_db_endpoint" {
  description = "Writer-endpoint van de CS3 HR-database."
  value       = aws_rds_cluster.hr.endpoint
}

output "hr_db_arn" {
  description = "ARN van het CS3 HR-cluster (voor de RDS Data API)."
  value       = aws_rds_cluster.hr.arn
}

output "hr_db_secret_arn" {
  description = "Secret met de inloggegevens van de CS3 HR-database."
  value       = aws_secretsmanager_secret.hr_db.arn
}
