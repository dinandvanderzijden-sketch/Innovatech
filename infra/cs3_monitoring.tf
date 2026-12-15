# ---------------------------------------------------------------- CS3 monitoring
# Portaalhealth, workflowfouten en de HR-database uit ontwerp 4.9.

resource "aws_cloudwatch_metric_alarm" "cs3_portal_5xx" {
  alarm_name          = "${local.name}-cs3-portal-5xx"
  alarm_description   = "Het CS3-portaal geeft 5xx-fouten terug"
  namespace           = "AWS/ApplicationELB"
  metric_name         = "HTTPCode_Target_5XX_Count"
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 5
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"

  dimensions = {
    LoadBalancer = aws_lb.soar.arn_suffix
    TargetGroup  = aws_lb_target_group.portal.arn_suffix
  }
}

resource "aws_cloudwatch_metric_alarm" "cs3_hr_db_cpu" {
  alarm_name          = "${local.name}-cs3-hr-db-cpu"
  alarm_description   = "CPU van de Aurora HR-database boven 80%"
  namespace           = "AWS/RDS"
  metric_name         = "CPUUtilization"
  statistic           = "Average"
  period              = 300
  evaluation_periods  = 2
  threshold           = 80
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"

  dimensions = {
    DBClusterIdentifier = aws_rds_cluster.hr.cluster_identifier
  }
}

resource "aws_cloudwatch_metric_alarm" "cs3_lifecycle_lambda_errors" {
  alarm_name          = "${local.name}-cs3-lifecycle-lambda-errors"
  alarm_description   = "De CS3 lifecycle-Lambda geeft fouten"
  namespace           = "AWS/Lambda"
  metric_name         = "Errors"
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"

  dimensions = {
    FunctionName = aws_lambda_function.cs3_lifecycle.function_name
  }
}

resource "aws_cloudwatch_dashboard" "cs3" {
  dashboard_name = "${local.name}-cs3"

  dashboard_body = jsonencode({
    widgets = [
      {
        type   = "text"
        x      = 0
        y      = 0
        width  = 24
        height = 2
        properties = {
          markdown = "# CS3 employee lifecycle\nPortaal, Step Functions-workflow, Aurora HR-database en DLQ."
        }
      },
      {
        type   = "metric"
        x      = 0
        y      = 2
        width  = 12
        height = 6
        properties = {
          title  = "Step Functions-uitvoeringen"
          region = var.aws_region
          view   = "timeSeries"
          stat   = "Sum"
          period = 300
          metrics = [
            ["AWS/States", "ExecutionsSucceeded", "StateMachineArn", aws_sfn_state_machine.cs3_lifecycle.arn],
            ["AWS/States", "ExecutionsFailed", "StateMachineArn", aws_sfn_state_machine.cs3_lifecycle.arn],
            ["AWS/States", "ExecutionsAborted", "StateMachineArn", aws_sfn_state_machine.cs3_lifecycle.arn],
          ]
        }
      },
      {
        type   = "metric"
        x      = 12
        y      = 2
        width  = 12
        height = 6
        properties = {
          title  = "Portaal (interne ALB)"
          region = var.aws_region
          view   = "timeSeries"
          stat   = "Sum"
          period = 300
          metrics = [
            ["AWS/ApplicationELB", "HTTPCode_Target_5XX_Count", "LoadBalancer", aws_lb.soar.arn_suffix, "TargetGroup", aws_lb_target_group.portal.arn_suffix],
            ["AWS/ApplicationELB", "RequestCount", "LoadBalancer", aws_lb.soar.arn_suffix, "TargetGroup", aws_lb_target_group.portal.arn_suffix],
          ]
        }
      },
      {
        type   = "metric"
        x      = 0
        y      = 8
        width  = 12
        height = 6
        properties = {
          title  = "Aurora HR-database"
          region = var.aws_region
          view   = "timeSeries"
          stat   = "Average"
          period = 300
          metrics = [
            ["AWS/RDS", "CPUUtilization", "DBClusterIdentifier", aws_rds_cluster.hr.cluster_identifier],
            ["AWS/RDS", "DatabaseConnections", "DBClusterIdentifier", aws_rds_cluster.hr.cluster_identifier],
          ]
        }
      },
      {
        type   = "metric"
        x      = 12
        y      = 8
        width  = 12
        height = 6
        properties = {
          title  = "Lifecycle-Lambda en DLQ"
          region = var.aws_region
          view   = "timeSeries"
          stat   = "Sum"
          period = 300
          metrics = [
            ["AWS/Lambda", "Errors", "FunctionName", aws_lambda_function.cs3_lifecycle.function_name],
            ["AWS/Lambda", "Invocations", "FunctionName", aws_lambda_function.cs3_lifecycle.function_name],
            ["AWS/SQS", "ApproximateNumberOfMessagesVisible", "QueueName", aws_sqs_queue.cs3_lifecycle_dlq.name],
          ]
        }
      },
    ]
  })
}

output "cs3_dashboard_name" {
  description = "Naam van het CloudWatch-dashboard voor CS3."
  value       = aws_cloudwatch_dashboard.cs3.dashboard_name
}
