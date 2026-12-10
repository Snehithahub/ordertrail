# Tracking events, per-order summaries and alerts (single-table design, see src/ordertrail/ddb_repo.py).
resource "aws_dynamodb_table" "events" {
  name                        = "${var.name}-events"
  billing_mode                = "PAY_PER_REQUEST" # on-demand: no capacity planning for bursty carrier webhooks
  hash_key                    = "pk"
  range_key                   = "sk"
  deletion_protection_enabled = var.deletion_protection

  attribute {
    name = "pk"
    type = "S"
  }
  attribute {
    name = "sk"
    type = "S"
  }

  point_in_time_recovery {
    enabled = true # restore to any second in the last 35 days
  }
  server_side_encryption {
    enabled = true
  }
  ttl {
    attribute_name = "expires_at" # alerts expire after 30 days
    enabled        = true
  }
}
