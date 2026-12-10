# OrderTrail

Delivery SLA monitoring for an e-commerce or logistics team. Orders live in **PostgreSQL (Amazon RDS)**; carrier tracking events live in **Amazon DynamoDB**. OrderTrail joins the two and decides each order's status. It flags late, stuck and at-risk deliveries along with data-quality problems, writes alerts back to DynamoDB, and reports on-time rates per warehouse and carrier. The **Terraform** in `infra/terraform` describes how it runs on AWS: a VPC, an Auto Scaling group behind a load balancer, and daily EBS snapshots.

## Why two databases

| data | store | why |
|---|---|---|
| orders, warehouses, carriers | RDS PostgreSQL | relational, needs foreign keys, constraints and range queries by date |
| tracking events (bursty carrier webhooks), alerts | DynamoDB | high write volume, access always by order id, no capacity planning (on-demand) |

## What it does

1. **Ingest:** `POST /events` takes a tracking event from a carrier. The order must exist in RDS, which is a cross-store integrity check. The event and the order's summary are written in **one DynamoDB transaction** with `attribute_not_exists`, so a retried webhook returns `200 duplicate` and never adds a second copy. The same event id sent with different content gets `409`.
2. **Scan:** `POST /scans` or `python -m ordertrail.scan` reads orders from RDS in keyset-paginated pages. For each page it fetches every order's events from DynamoDB with `BatchGetItem` (100 keys per call, calls in parallel, unprocessed keys retried with jittered backoff). Then it classifies each order:

   | status | rule |
   |---|---|
   | `delivered_on_time` / `delivered_late` | delivered before or after `promised_by` (with hours late) |
   | `breached` | promise passed, not delivered |
   | `stuck` | open shipment with no event for 48 h |
   | `at_risk` | 80% of the promised time used and not yet out for delivery |
   | `not_shipped`, `returned`, `on_track` | as named |

   It also flags issues: events out of order (DELIVERED before SHIPPED), an event stamped before the order existed, and carrier exceptions.
3. **Alerts:** one item per order per day (`ALERT#<day>` / `ORDER#<id>`) with a 30-day TTL. Re-running a scan overwrites the items instead of duplicating them. A JSON report goes to `OT_REPORT_DIR`, which is the EBS data volume on AWS.
4. **Reports:** `GET /reports/sla?group_by=warehouse_id|carrier_id` returns the on-time rate and p50/p90 hours late per group.

### DynamoDB single-table design

```
pk = ORDER#<order_id>    sk = EVENT#<event_id>   full event (source of truth)
pk = ORDER#<order_id>    sk = SUMMARY            compact list of the order's events (read by the scan)
pk = ALERT#<yyyy-mm-dd>  sk = ORDER#<order_id>   alert, expires via TTL
```

**Why the summary item.** The first version made one `Query` per order: 20,000 requests for 20,000 orders, about 93 s locally (216 orders/s). Keeping a per-order summary up to date inside the same transaction as the event write lets the scan use `BatchGetItem` instead, at 100 orders per request (about 200 requests in all). The scan dropped to **11.6 s, 8× faster**, with identical results.

## Results (`results/bench.json`)

`scripts/seed.py` generates 20,000 orders and 86,372 events from known scenarios: on time, late, stuck, breached, at risk, returned, out-of-order and clock-skewed events. `scripts/bench.py` then scans everything and compares the scan's output with that answer key.

| metric | value |
|---|---|
| orders / events scanned | 20,000 / 86,372 |
| scan time (median of 3) | 11.6 s (~1,700 orders/s) |
| wrong statuses | 0 |
| alerts expected / stored / missed / false | 3,897 / 3,897 / 0 / 0 |

These numbers come from local Docker (`postgres:16-alpine` and `amazon/dynamodb-local`) on a laptop, not from AWS. The data is synthetic.

## AWS layout (`infra/terraform`)

```
                     Internet
                        │
            ┌───────────▼────────────┐  public subnets (2 AZs)
            │  Application Load Bal. │  + NAT gateway
            └───────────┬────────────┘
                        │ :8080 (SG: only from ALB)
     ┌──────────────────▼───────────────────┐  private subnets (2 AZs)
     │ EC2 Auto Scaling group (min 2, max 6)│  ──► DynamoDB (gateway VPC endpoint)
     │ Docker container, IMDSv2, no SSH     │  ──► ECR / Secrets Manager / logs via NAT
     │ encrypted EBS data volume /data      │
     └──────────────────┬───────────────────┘
                        │ :5432 (SG: only from app)
            ┌───────────▼────────────┐  database subnets (2 AZs, no internet route)
            │ RDS PostgreSQL 16      │
            └────────────────────────┘
```

| concern | how |
|---|---|
| **Network** | VPC across 2–3 AZs with public, private and database subnets; database subnets have no internet route; DynamoDB gateway endpoint; VPC flow logs |
| **Security groups** | internet → ALB :80/443 → app :8080 → RDS :5432, each tier open only to the tier in front of it |
| **Compute** | launch template (Amazon Linux 2023, IMDSv2 only, encrypted gp3 root and data volumes) running the container from ECR; SSM Session Manager instead of SSH |
| **Auto scaling** | ASG across private subnets with ELB health checks; target tracking on average CPU (60%) **and** ALB requests per target; rolling instance refresh when the launch template changes |
| **Health checks** | the ALB checks `/health`, which is process-only. It deliberately does not check the databases, so a short RDS blip can't make the ASG replace every healthy instance. `/ready` checks both stores. |
| **RDS** | private, encrypted, `rds.force_ssl=1`, password managed by RDS in Secrets Manager (never in state or on disk), storage autoscaling, optional Multi-AZ |
| **Backups** | **EBS:** Data Lifecycle Manager snapshots each instance's data volume daily (boot volume excluded) and keeps 7. **RDS:** automated backups with point-in-time restore. **DynamoDB:** point-in-time recovery (35 days). |
| **IAM** | the instance role can use only its own table, read only its own DB secret, and write only its own log group |

`terraform fmt -check` and `terraform validate` run in CI. The stack has not yet been applied to a live AWS account. Deploying it is described below.

## Run locally

```bash
docker compose up -d db dynamodb
uv venv && uv pip install -e . pytest httpx
cp .env.example .env && set -a && . ./.env && set +a
python scripts/seed.py --orders 20000      # load PostgreSQL + DynamoDB Local
python scripts/bench.py                    # scan + compare with the answer key
python -m pytest -q                        # 53 tests (unit + integration against real PostgreSQL and DynamoDB Local)
docker compose up -d api                   # API on http://localhost:8080/docs
```

## Deploy to AWS

```bash
cd infra/terraform
terraform init
terraform apply -var-file=example.tfvars -target=aws_ecr_repository.app   # create the image registry first
REPO=$(terraform output -raw ecr_repository_url)
aws ecr get-login-password | docker login --username AWS --password-stdin ${REPO%/*}
docker build -t $REPO:latest ../.. && docker push $REPO:latest
terraform apply -var-file=example.tfvars                                   # everything else
curl $(terraform output -raw url)/ready
psql ... -f ../../sql/schema.sql   # once, e.g. from an instance via SSM Session Manager
terraform destroy -var-file=example.tfvars                                 # the NAT gateway and ALB bill hourly
```

## Layout

```
src/ordertrail/  api.py (FastAPI)  scan.py  sla.py (pure rules)  rds_repo.py  ddb_repo.py  models.py  synth.py
sql/schema.sql   scripts/seed.py  scripts/bench.py   tests/   infra/terraform/   .github/workflows/ci.yml
```
