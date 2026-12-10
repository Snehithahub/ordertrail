variable "name" {
  description = "Prefix for every resource name"
  type        = string
  default     = "ordertrail"
}

variable "region" {
  type    = string
  default = "ap-south-1"
}

variable "vpc_cidr" {
  type    = string
  default = "10.20.0.0/16"
}

variable "az_count" {
  description = "Availability zones to spread subnets, instances and the database over"
  type        = number
  default     = 2
  validation {
    condition     = var.az_count >= 2 && var.az_count <= 3
    error_message = "Use 2 or 3 AZs (the ALB and the RDS subnet group need at least 2)."
  }
}

variable "nat_per_az" {
  description = "One NAT gateway per AZ (resilient, costs more) instead of a single shared one"
  type        = bool
  default     = false
}

variable "image_tag" {
  description = "Container image tag in ECR to run on the instances"
  type        = string
  default     = "latest"
}

variable "instance_type" {
  type    = string
  default = "t3.small"
}

variable "asg_min" {
  type    = number
  default = 2
}

variable "asg_desired" {
  type    = number
  default = 2
}

variable "asg_max" {
  type    = number
  default = 6
}

variable "cpu_target" {
  description = "Target average CPU % for the target-tracking scaling policy"
  type        = number
  default     = 60
}

variable "requests_per_target" {
  description = "Target ALB requests per instance per minute for the second scaling policy"
  type        = number
  default     = 1000
}

variable "data_volume_gb" {
  description = "Size of the extra encrypted EBS data volume on each instance (logs and scan buffers)"
  type        = number
  default     = 20
}

variable "snapshot_retain_count" {
  description = "Daily EBS snapshots to keep (Data Lifecycle Manager)"
  type        = number
  default     = 7
}

variable "db_instance_class" {
  type    = string
  default = "db.t4g.micro"
}

variable "db_allocated_storage" {
  type    = number
  default = 20
}

variable "db_multi_az" {
  description = "Standby replica in a second AZ with automatic failover"
  type        = bool
  default     = false
}

variable "db_backup_retention_days" {
  type    = number
  default = 7
}

variable "deletion_protection" {
  description = "Protect RDS and DynamoDB from accidental deletes. Set false for a throwaway demo stack."
  type        = bool
  default     = true
}

variable "certificate_arn" {
  description = "ACM certificate for HTTPS on the ALB. Empty = HTTP only (demo)."
  type        = string
  default     = ""
}

variable "api_key_ssm_parameter" {
  description = "Name of an SSM SecureString parameter holding the API key for write endpoints. Empty = no key."
  type        = string
  default     = ""
}
