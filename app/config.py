from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application configuration, loaded from environment variables.

    Kept deliberately flat and small. Grows as features require; don't
    add fields speculatively.
    """

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    environment: str = "development"
    frontend_url: str = "http://localhost:3000"

    # Database — asyncpg DSN. Local dev uses the Cloud SQL Auth Proxy on
    # localhost:5432; production uses the Unix socket form via Cloud Run's
    # --add-cloudsql-instances flag.
    database_url: str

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

    # Stuck-job sweeper threshold. On app startup, any import_jobs
    # with status='running' older than this are marked 'failed'.
    stuck_job_threshold_minutes: int = 60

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

    @property
    def is_production(self) -> bool:
        return self.environment == "production"


settings = Settings()
