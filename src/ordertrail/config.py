"""Settings come from environment variables (prefix OT_).

Locally they point at docker compose (PostgreSQL + DynamoDB Local). On AWS the launch template sets
OT_PG_SECRET_ARN instead of a password, and the instance role grants DynamoDB and Secrets Manager access,
so no credentials are stored on the machine.
"""
from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="OT_", env_file=".env", extra="ignore")

    aws_region: str = "ap-south-1"

    # PostgreSQL (RDS). Either a full DSN (local) or host/db plus a Secrets Manager ARN (AWS).
    pg_dsn: str | None = None
    pg_host: str | None = None
    pg_port: int = 5432
    pg_db: str = "ordertrail"
    pg_secret_arn: str | None = None
    pg_pool_min: int = 1
    pg_pool_max: int = 10

    # DynamoDB. endpoint_url is only set for DynamoDB Local.
    ddb_table: str = "ordertrail-events"
    ddb_endpoint_url: str | None = None

    # SLA rules
    stuck_after_hours: float = 48.0      # no tracking event for this long on an open shipment
    at_risk_ratio: float = 0.8           # open shipment that has used 80% of its promised time without going out for delivery
    scan_page_size: int = 500            # orders per RDS page during a scan (DynamoDB BatchGet caps at 100 keys)

    # Where scan reports are written. On AWS this is the encrypted EBS data volume (/data/reports),
    # which Data Lifecycle Manager snapshots daily, so reports survive instance scale-in.
    report_dir: str | None = None


@lru_cache
def get_settings() -> Settings:
    return Settings()
