terraform {
  required_version = ">= 1.8, < 2.0"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.73.0"
    }
    archive = {
      source  = "hashicorp/archive"
      version = "~> 2.8.1"
    }
  }
}

provider "aws" {
  region = "eu-central-1"
}

variable "token_sha256" {
  type        = string
  description = "SHA-256-Prüfwert des 256-Bit-Tokens in Hex-Kleinschreibung."
  validation {
    condition     = can(regex("^[0-9a-f]{64}$", var.token_sha256))
    error_message = "Der Prüfwert muss aus 64 kleinen Hexzeichen bestehen."
  }
}

resource "aws_dynamodb_table" "history" {
  name                        = "location-history"
  billing_mode                = "PAY_PER_REQUEST"
  hash_key                    = "device_id"
  range_key                   = "timestamp"
  deletion_protection_enabled = true
  attribute {
    name = "device_id"
    type = "S"
  }
  attribute {
    name = "timestamp"
    type = "S"
  }
}

resource "aws_iam_role" "writer" {
  name = "location-history-writer"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "sts:AssumeRole"
      Principal = { Service = "lambda.amazonaws.com" }
    }]
  })
}

locals {
  function_name = "location-history-ingest"
}

resource "aws_cloudwatch_log_group" "ingest" {
  name              = "/aws/lambda/${local.function_name}"
  retention_in_days = 7
}

resource "aws_iam_role_policy" "write" {
  role = aws_iam_role.writer.id
  name = "insert-location"
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = "dynamodb:PutItem"
      Resource = aws_dynamodb_table.history.arn
      }, {
      Effect   = "Allow"
      Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
      Resource = "${aws_cloudwatch_log_group.ingest.arn}:log-stream:*"
    }]
  })
}

data "archive_file" "package" {
  type        = "zip"
  source_file = "${path.module}/../src/ingest.py"
  output_path = "${path.module}/ingest.zip"
}

resource "aws_lambda_function" "ingest" {
  function_name    = local.function_name
  role             = aws_iam_role.writer.arn
  runtime          = "python3.13"
  handler          = "ingest.handler"
  architectures    = ["arm64"]
  memory_size      = 128
  timeout          = 10
  filename         = data.archive_file.package.output_path
  source_code_hash = data.archive_file.package.output_base64sha256
  environment {
    variables = {
      TABLE_NAME   = aws_dynamodb_table.history.name
      TOKEN_SHA256 = var.token_sha256
    }
  }
  depends_on = [aws_iam_role_policy.write]
}

resource "aws_apigatewayv2_api" "history" {
  name          = "location-history"
  protocol_type = "HTTP"
}

resource "aws_apigatewayv2_integration" "writer" {
  api_id                 = aws_apigatewayv2_api.history.id
  integration_type       = "AWS_PROXY"
  integration_method     = "POST"
  integration_uri        = aws_lambda_function.ingest.invoke_arn
  payload_format_version = "2.0"
}

resource "aws_apigatewayv2_route" "points" {
  api_id    = aws_apigatewayv2_api.history.id
  route_key = "POST /points"
  target    = "integrations/${aws_apigatewayv2_integration.writer.id}"
}

resource "aws_apigatewayv2_stage" "live" {
  api_id      = aws_apigatewayv2_api.history.id
  name        = "$default"
  auto_deploy = true
  default_route_settings {
    throttling_burst_limit = 10
    throttling_rate_limit  = 5
  }
}

resource "aws_lambda_permission" "points" {
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.ingest.function_name
  principal     = "apigateway.amazonaws.com"
  source_arn    = "${aws_apigatewayv2_api.history.execution_arn}/$default/POST/points"
}

output "points_url" {
  value = "${aws_apigatewayv2_api.history.api_endpoint}/points"
}
