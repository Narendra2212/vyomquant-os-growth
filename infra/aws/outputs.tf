output "public_ip" {
  value = aws_eip.growth.public_ip
}

output "instance_id" {
  value = aws_instance.growth.id
}

output "bucket" {
  value = aws_s3_bucket.growth.id
}

output "release_key" {
  value = aws_s3_object.app.key
}

output "ssm_path" {
  value = local.ssm_path
}

output "urls" {
  value = {
    approvals = "https://${var.growth_domain}/approvals"
    n8n       = "https://${var.n8n_domain}"
    join      = "https://${var.growth_domain}/join"
  }
}

output "dns_records_needed" {
  value = var.route53_zone_id == "" ? "Create A records: ${var.growth_domain} and ${var.n8n_domain} -> ${aws_eip.growth.public_ip}" : "Route53 records created"
}

output "region" {
  value = var.region
}
