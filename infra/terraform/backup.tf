# Backups, one mechanism per store:
#   EBS data volumes - Data Lifecycle Manager: daily snapshot of every instance tagged Snapshot=daily
#                      (boot volume excluded), keep the last snapshot_retain_count
#   RDS              - automated daily backups + point-in-time restore (rds.tf, backup_retention_period)
#   DynamoDB         - point-in-time recovery, any second in the last 35 days (dynamodb.tf)
resource "aws_dlm_lifecycle_policy" "data_volumes" {
  description        = "${var.name} daily EBS data-volume snapshots"
  execution_role_arn = aws_iam_role.dlm.arn
  state              = "ENABLED"

  policy_details {
    resource_types = ["INSTANCE"]
    target_tags = {
      Snapshot = "daily"
    }
    parameters {
      exclude_boot_volume = true
      no_reboot           = true
    }

    schedule {
      name      = "daily-0300-ist"
      copy_tags = true
      create_rule {
        interval      = 24
        interval_unit = "HOURS"
        times         = ["21:30"] # UTC = 03:00 IST
      }
      retain_rule {
        count = var.snapshot_retain_count
      }
      tags_to_add = {
        SnapshotCreator = "dlm"
      }
    }
  }
}
