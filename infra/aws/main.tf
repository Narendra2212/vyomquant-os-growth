terraform {
  required_version = ">= 1.6"
  required_providers {
    aws     = { source = "hashicorp/aws", version = "~> 5.60" }
    random  = { source = "hashicorp/random", version = "~> 3.6" }
    archive = { source = "hashicorp/archive", version = "~> 2.4" }
  }
}

provider "aws" {
  region = var.region
  default_tags {
    tags = { Project = var.project, ManagedBy = "terraform" }
  }
}

data "aws_caller_identity" "me" {}

locals {
  ssm_path = "/${var.project}"
}

# ---------------- network ----------------

data "aws_vpc" "default" {
  default = true
}

resource "aws_security_group" "growth" {
  name        = "${var.project}-sg"
  description = "HTTPS for growth-api and n8n. No SSH: use SSM Session Manager."
  vpc_id      = data.aws_vpc.default.id

  ingress {
    description = "HTTP (Let's Encrypt challenge + redirect)"
    from_port   = 80
    to_port     = 80
    protocol    = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
  }
  ingress {
    description = "HTTPS"
    from_port   = 443
    to_port     = 443
    protocol    = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
  }
  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
}

# ---------------- app bundle + backups bucket ----------------

resource "random_id" "suffix" {
  byte_length = 4
}

resource "aws_s3_bucket" "growth" {
  bucket = "${var.project}-${random_id.suffix.hex}"
}

resource "aws_s3_bucket_public_access_block" "growth" {
  bucket                  = aws_s3_bucket.growth.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "growth" {
  bucket = aws_s3_bucket.growth.id
  rule {
    apply_server_side_encryption_by_default { sse_algorithm = "AES256" }
  }
}

resource "aws_s3_bucket_versioning" "growth" {
  bucket = aws_s3_bucket.growth.id
  versioning_configuration { status = "Enabled" }
}

resource "aws_s3_bucket_lifecycle_configuration" "growth" {
  bucket = aws_s3_bucket.growth.id
  rule {
    id     = "expire-backups"
    status = "Enabled"
    filter { prefix = "backups/" }
    expiration { days = var.backup_retention_days }
    noncurrent_version_expiration { noncurrent_days = 7 }
  }
}

data "archive_file" "app" {
  type        = "zip"
  source_dir  = "${path.module}/../.."
  output_path = "${path.module}/.build/app.zip"
  excludes = [
    ".env", "backups", "infra/aws/.terraform", "infra/aws/.build", "infra/aws/terraform.tfstate",
    "infra/aws/terraform.tfstate.backup", "infra/aws/terraform.tfvars", ".pytest_cache", ".git",
  ]
}

resource "aws_s3_object" "app" {
  bucket = aws_s3_bucket.growth.id
  key    = "releases/app-${data.archive_file.app.output_md5}.zip"
  source = data.archive_file.app.output_path
  etag   = data.archive_file.app.output_md5
}

# ---------------- secrets & config (SSM Parameter Store) ----------------
# Generated secrets live only in SSM (SecureString). Third-party API keys are added by you with
# `aws ssm put-parameter` (see tasks.md) so they never enter Terraform variables.

resource "random_password" "secret" {
  for_each = toset(["POSTGRES_PASSWORD", "GROWTH_API_KEY", "GROWTH_SECRET", "ADMIN_PASSWORD", "PRODUCT_WEBHOOK_SECRET"])
  length   = 40
  special  = false
}

resource "aws_ssm_parameter" "generated" {
  for_each = random_password.secret
  name     = "${local.ssm_path}/${each.key}"
  type     = "SecureString"
  value    = each.value.result
}

resource "aws_ssm_parameter" "config" {
  for_each = {
    GROWTH_DOMAIN             = var.growth_domain
    N8N_DOMAIN                = var.n8n_domain
    GROWTH_PUBLIC_URL         = "https://${var.growth_domain}"
    APP_URL                   = var.app_url
    ADMIN_USER                = var.admin_user
    COMPANY_LEGAL_NAME        = var.company_legal_name
    COMPANY_JURISDICTION_CITY = var.company_jurisdiction_city
    GROWTH_API_URL            = "http://growth-api:8080"
    BACKUP_BUCKET             = aws_s3_bucket.growth.id
  }
  name  = "${local.ssm_path}/${each.key}"
  type  = "String"
  value = each.value
}

# ---------------- IAM (least privilege) ----------------

resource "aws_iam_role" "growth" {
  name = "${var.project}-ec2"
  assume_role_policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Principal = { Service = "ec2.amazonaws.com" }, Action = "sts:AssumeRole" }]
  })
}

resource "aws_iam_role_policy_attachment" "ssm_core" {
  role       = aws_iam_role.growth.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"
}

resource "aws_iam_role_policy" "growth" {
  name = "${var.project}-access"
  role = aws_iam_role.growth.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "ReadOwnParameters"
        Effect   = "Allow"
        Action   = ["ssm:GetParametersByPath", "ssm:GetParameters", "ssm:GetParameter"]
        Resource = "arn:aws:ssm:${var.region}:${data.aws_caller_identity.me.account_id}:parameter${local.ssm_path}*"
      },
      {
        Sid      = "ReadReleases"
        Effect   = "Allow"
        Action   = ["s3:GetObject"]
        Resource = "${aws_s3_bucket.growth.arn}/releases/*"
      },
      {
        Sid      = "WriteBackups"
        Effect   = "Allow"
        Action   = ["s3:PutObject"]
        Resource = "${aws_s3_bucket.growth.arn}/backups/*"
      },
    ]
  })
}

resource "aws_iam_instance_profile" "growth" {
  name = "${var.project}-ec2"
  role = aws_iam_role.growth.name
}

# ---------------- instance ----------------

data "aws_ssm_parameter" "ubuntu_arm" {
  name = "/aws/service/canonical/ubuntu/server/24.04/stable/current/arm64/hvm/ebs-gp3/ami-id"
}

resource "aws_instance" "growth" {
  ami                    = data.aws_ssm_parameter.ubuntu_arm.value
  instance_type          = var.instance_type
  vpc_security_group_ids = [aws_security_group.growth.id]
  iam_instance_profile   = aws_iam_instance_profile.growth.name

  metadata_options {
    http_tokens = "required" # IMDSv2 only
  }

  root_block_device {
    volume_size = var.disk_gb
    volume_type = "gp3"
    encrypted   = true
  }

  user_data = templatefile("${path.module}/user_data.sh.tftpl", {
    region      = var.region
    ssm_path    = local.ssm_path
    bucket      = aws_s3_bucket.growth.id
    release_key = aws_s3_object.app.key
  })

  tags = { Name = var.project }

  depends_on = [aws_ssm_parameter.generated, aws_ssm_parameter.config, aws_iam_role_policy.growth]

  lifecycle {
    ignore_changes = [ami, user_data] # app updates go through deploy.sh, not instance replacement
  }
}

resource "aws_eip" "growth" {
  instance = aws_instance.growth.id
  domain   = "vpc"
}

# ---------------- DNS (optional) ----------------

resource "aws_route53_record" "growth" {
  for_each = var.route53_zone_id == "" ? {} : { growth = var.growth_domain, n8n = var.n8n_domain }
  zone_id  = var.route53_zone_id
  name     = each.value
  type     = "A"
  ttl      = 300
  records  = [aws_eip.growth.public_ip]
}

# ---------------- cost guardrail ----------------

resource "aws_budgets_budget" "growth" {
  count        = var.alert_email == "" ? 0 : 1
  name         = "${var.project}-monthly"
  budget_type  = "COST"
  limit_amount = tostring(var.monthly_budget_usd)
  limit_unit   = "USD"
  time_unit    = "MONTHLY"

  cost_filter {
    name   = "TagKeyValue"
    values = [format("user:Project$%s", var.project)] # activate the "Project" cost allocation tag in Billing
  }

  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 80
    threshold_type             = "PERCENTAGE"
    notification_type          = "FORECASTED"
    subscriber_email_addresses = [var.alert_email]
  }
}
