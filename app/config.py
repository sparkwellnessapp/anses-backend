from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application configuration, loaded from environment variables.

    Kept deliberately flat and small. Grows as features require; don't
    add fields speculatively.
    """

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    environment: str = "development"
    frontend_url: str = "http://localhost:3000"

    # Database — asyncpg DSN. Production points at Supabase's *session*
    # pooler (port 5432); see app/database.py for why not the transaction
    # pooler on 6543.
    database_url: str

    @field_validator("database_url", "jwt_secret", "admin_password_hash", mode="before")
    @classmethod
    def _strip_secret(cls, v: object) -> object:
        # Secret Manager stores payloads byte-for-byte, so a secret written
        # with a trailing newline yields one here. In a DSN that newline
        # lands inside the database name and surfaces as a baffling
        # InvalidCatalogNameError at request time rather than at startup.
        return v.strip() if isinstance(v, str) else v

    # GCS — bucket is shared with the pipeline repo via path-prefix
    # separation. This repo writes exclusively under `public/`.
    gcs_bucket_name: str = "anses-certificates"
    gcp_project_id: str = "agentinian-consulate-in-israel"

    # Signed URL lifetime for public downloads. Short-lived so shared URLs
    # can't be hoarded, long enough for a slow mobile download.
    signed_url_expiry_minutes: int = 15

    # JWT — secret comes from Secret Manager (anses_jwt_secret), reused
    # from the pipeline repo (same admin, same token scheme).
    jwt_secret: str = "change-me-in-production"
    jwt_algorithm: str = "HS256"
    jwt_expiry_hours: int = 24

    # Bcrypt-hashed admin password from Secret Manager (anses_admin_password_hash).
    # Single shared password; same as the pipeline's admin login.
    admin_password_hash: str = ""

    # Drive importer tuning. Concurrency is per-job; keep low enough that
    # two simultaneous imports don't trip Drive's per-user quota
    # (300 req / 100 sec). Single-import bottleneck is more often the
    # GCS upload, not Drive's API.
    drive_import_concurrency: int = 10

    # Progress flush thresholds for import jobs.
    # Whichever fires first triggers a DB write. See drive_importer.py.
    import_progress_flush_every_files: int = 10
    import_progress_flush_every_seconds: float = 5.0

    # Stuck-job sweeper thresholds, applied on app startup.
    #
    # 'running' gets a generous window because a large import legitimately
    # takes a while, and during a Cloud Run revision switch the outgoing
    # instance may still be working while the new one boots.
    stuck_job_threshold_minutes: int = 60
    # 'pending' only ever lasts the few milliseconds between the INSERT and
    # the background task flipping it to 'running'. Anything older than this
    # is an orphan — and orphans block their semester, since the submit
    # endpoints reject a new job while one is 'pending' or 'running'.
    stuck_pending_job_threshold_minutes: int = 5

    # PDF size sanity bounds (in bytes). Drive returns suspicious files
    # silently sometimes; these reject obvious garbage early.
    pdf_min_bytes: int = 1024            # 1 KB
    pdf_max_bytes: int = 10 * 1024 * 1024  # 10 MB

    # Sign-job service tuning.
    sign_job_concurrency: int = 5

    # GCS path for the singleton consulate seal PNG.
    # Replace the object at this path via PUT /api/admin/seal.
    seal_gcs_path: str = "assets/seal.png"

    # Maximum upload size for signature and seal PNG assets (5 MB).
    signature_max_bytes: int = 5 * 1024 * 1024

    # Task 5: password reset via Gmail API + Secret Manager dynamic reading.
    admin_password_hash_secret_name: str = "anses_admin_password_hash"
    gmail_sa_key_secret_name: str = "gmail_sa_key"
    gmail_sender_email: str = "cgtel@mrecic.gov.ar"
    password_reset_token_ttl_seconds: int = 3600
    password_min_length: int = 12

    @property
    def is_production(self) -> bool:
        return self.environment == "production"


settings = Settings()
