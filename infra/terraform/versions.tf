terraform {
  required_version = ">= 1.6"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.70"
    }
  }
  # For a team setup, keep state in S3 with locking, for example:
  # backend "s3" { bucket = "my-tf-state" key = "ordertrail/terraform.tfstate" region = "ap-south-1" use_lockfile = true }
}

provider "aws" {
  region = var.region
  default_tags {
    tags = {
      Project   = var.name
      ManagedBy = "terraform"
    }
  }
}
