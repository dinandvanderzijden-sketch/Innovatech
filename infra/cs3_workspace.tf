# ---------------------------------------------------------------- CS3 werkplek
# De werkplek is een rolgebonden EC2-instantie uit de golden AL2023-AMI. De
# Step Functions-Lambda start en stopt de instantie (ontwerp 4.6); SSM speelt
# de baseline en rolapplicaties uit. De werkplek heeft geen inbound poorten en
# staat in de eigen workspace-subnetten, los van de HR-database.

data "aws_iam_policy_document" "cs3_workspace_assume" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["ec2.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "cs3_workspace" {
  name               = "${local.name}-cs3-workspace"
  description        = "Rol van de rolgebonden CS3-werkplek"
  assume_role_policy = data.aws_iam_policy_document.cs3_workspace_assume.json
}

resource "aws_iam_role_policy_attachment" "cs3_workspace_ssm" {
  role       = aws_iam_role.cs3_workspace.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"
}

resource "aws_iam_instance_profile" "cs3_workspace" {
  name = "${local.name}-cs3-workspace"
  role = aws_iam_role.cs3_workspace.name
}

resource "aws_security_group" "cs3_workspace" {
  name        = "${local.name}-cs3-workspace"
  description = "CS3-werkplek: geen inbound, alleen HTTPS uitgaand voor SSM en patching"
  vpc_id      = aws_vpc.workload.id

  egress {
    description = "HTTPS naar NAT/SSM-endpoints voor beheer en patching"
    from_port   = 443
    to_port     = 443
    protocol    = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
  }

  egress {
    description = "DNS naar de VPC-resolver"
    from_port   = 53
    to_port     = 53
    protocol    = "udp"
    cidr_blocks = [var.workload_vpc_cidr]
  }

  tags = {
    Name      = "${local.name}-cs3-workspace"
    Component = "cs3-workspace"
  }
}
