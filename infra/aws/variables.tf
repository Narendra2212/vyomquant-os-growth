variable "region" {
  description = "AWS region. ap-south-1 (Mumbai) keeps latency low for Indian users."
  type        = string
  default     = "ap-south-1"
}

variable "project" {
  type    = string
  default = "vyomquant-growth"
}

variable "instance_type" {
  description = "ARM (Graviton) instance. t4g.medium = 2 vCPU / 4 GB, enough for n8n + API + Postgres."
  type        = string
  default     = "t4g.medium"
}

variable "disk_gb" {
  type    = number
  default = 30
}

variable "growth_domain" {
  description = "e.g. growth.vyomquant.in"
  type        = string
}

variable "n8n_domain" {
  description = "e.g. n8n.vyomquant.in"
  type        = string
}

variable "route53_zone_id" {
  description = "Hosted zone for vyomquant.in. Leave empty if DNS is managed elsewhere (then create the A records by hand from the output IP)."
  type        = string
  default     = ""
}

variable "app_url" {
  type    = string
  default = "https://vyomquant.in"
}

variable "company_legal_name" {
  type    = string
  default = "VyomQuant Technologies"
}

variable "company_jurisdiction_city" {
  type = string
}

variable "admin_user" {
  type    = string
  default = "narendra"
}

variable "backup_retention_days" {
  type    = number
  default = 90
}

variable "alert_email" {
  description = "Email for the monthly AWS budget alert. Leave empty to skip."
  type        = string
  default     = ""
}

variable "monthly_budget_usd" {
  type    = number
  default = 60
}
