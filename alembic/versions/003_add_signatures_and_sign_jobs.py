"""add consul_signatures and sign_jobs tables

Adds:
    - 'signed' value to the existing certificate_source enum
    - sign_job_mode enum (override / append / skip_existing)
    - consul_signatures table  (consul signature image assets)
    - sign_jobs table          (background sign+upload job records)

Note: the Cloud SQL instance is shared with the pipeline repo, which already
owns a `signatures` table (different schema — worker names and cert GCS paths).
Our table is named `consul_signatures` to avoid the collision.

Revision ID: 003_add_signatures_and_sign_jobs
Revises: 002_add_cert_updated_at
Create Date: 2026-04-28
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "003_add_signatures_and_sign_jobs"
down_revision: str | None = "002_add_cert_updated_at"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


# New enum for sign job collision-handling mode.
# Distinct from import_job_mode — different set of values.
sign_job_mode = postgresql.ENUM(
    "override",
    "append",
    "skip_existing",
    name="sign_job_mode",
    create_type=False,
)

# Existing status enum reused by sign_jobs — not created here.
import_job_status = postgresql.ENUM(
    "pending",
    "running",
    "completed",
    "failed",
    name="import_job_status",
    create_type=False,
)


def upgrade() -> None:
    bind = op.get_bind()

    # ------------------------------------------------------------------ #
    # 1. Extend certificate_source with the new 'signed' value.
    #
    # ALTER TYPE ADD VALUE cannot run inside a transaction on PostgreSQL
    # < 12. Cloud SQL runs PostgreSQL ≥ 12, where it is transaction-safe
    # (the new value becomes visible after commit — fine here since no
    # 'signed' rows are inserted in this migration).
    # IF NOT EXISTS makes the statement idempotent on re-runs.
    # ------------------------------------------------------------------ #
    bind.execute(
        sa.text("ALTER TYPE certificate_source ADD VALUE IF NOT EXISTS 'signed'")
    )

    # ------------------------------------------------------------------ #
    # 2. Create sign_job_mode enum.
    # ------------------------------------------------------------------ #
    sign_job_mode.create(bind, checkfirst=True)

    # ------------------------------------------------------------------ #
    # 3. Create signatures table.
    #
    # Stores consultant signature image assets (PNG files in GCS).
    # No composite index needed — the table will never exceed ~10 rows.
    # ------------------------------------------------------------------ #
    op.create_table(
        "consul_signatures",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column(
            "gcs_path",
            sa.String(length=500),
            nullable=False,
            comment="GCS object path, e.g. assets/signatures/{uuid}.png",
        ),
        sa.Column(
            "is_active",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )

    # Reuse the set_updated_at() trigger function created in migration 002.
    op.execute(
        """
        CREATE TRIGGER trg_consul_signatures_updated_at
        BEFORE UPDATE ON consul_signatures
        FOR EACH ROW EXECUTE FUNCTION set_updated_at()
        """
    )

    # ------------------------------------------------------------------ #
    # 4. Create sign_jobs table.
    #
    # Tracks background sign+upload jobs. Reuses import_job_status for
    # the status column (identical four-value lifecycle). Introduces its
    # own sign_job_mode enum for the three-way collision-handling mode.
    # ------------------------------------------------------------------ #
    op.create_table(
        "sign_jobs",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column(
            "semester_id",
            sa.String(length=16),
            sa.ForeignKey("semesters.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("drive_folder_id", sa.String(length=255), nullable=False),
        # Ordered array of signature UUID strings — the rotation sequence
        # as shuffled at job start. Stored so the job is reproducible from
        # DB state alone without relying on re-randomisation.
        sa.Column("signature_ids", postgresql.JSONB(), nullable=False),
        sa.Column(
            "mode",
            sign_job_mode,
            nullable=False,
            server_default="skip_existing",
        ),
        sa.Column(
            "status",
            import_job_status,
            nullable=False,
            server_default="pending",
        ),
        sa.Column(
            "total_files",
            sa.Integer(),
            nullable=False,
            server_default="0",
        ),
        sa.Column(
            "signed_count",
            sa.Integer(),
            nullable=False,
            server_default="0",
            comment="Certs fully written to GCS + DB + Drive",
        ),
        sa.Column(
            "skipped_count",
            sa.Integer(),
            nullable=False,
            server_default="0",
        ),
        sa.Column(
            "error_count",
            sa.Integer(),
            nullable=False,
            server_default="0",
        ),
        sa.Column("error_details", postgresql.JSONB(), nullable=True),
        sa.Column(
            "started_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("completed_at", sa.TIMESTAMP(timezone=True), nullable=True),
    )

    op.create_index(
        "ix_sign_jobs_semester_started",
        "sign_jobs",
        ["semester_id", "started_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_sign_jobs_semester_started", table_name="sign_jobs")
    op.drop_table("sign_jobs")

    op.execute(
        "DROP TRIGGER IF EXISTS trg_consul_signatures_updated_at ON consul_signatures"
    )
    op.drop_table("consul_signatures")

    bind = op.get_bind()
    sign_job_mode.drop(bind, checkfirst=True)

    # certificate_source: removing the 'signed' value would require a full
    # type rebuild (ALTER TYPE DROP VALUE is not supported in PostgreSQL).
    # Left in place — an unused enum value is harmless, and a rebuild risks
    # data loss on any rows already carrying 'signed'.
