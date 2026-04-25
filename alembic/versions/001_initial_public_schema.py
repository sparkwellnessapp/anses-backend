"""initial public certificate distribution schema

Creates:
    - ENUM types: semester_status, certificate_source,
                  import_job_status, import_job_mode
    - Tables: semesters, public_certificates, import_jobs
    - Indexes and constraints per data model spec

Enum types are created explicitly up front (rather than via inline
`create_type=True`) so up/down migrations are deterministic and so
re-runs after partial failures don't trip over half-existing types.

Revision ID: 001_initial_public_schema
Revises:
Create Date: 2026-04-24

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# Alembic identifiers
revision: str = "001_initial_public_schema"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


# --- Enum type descriptors (reused in upgrade + downgrade) ------------

semester_status = postgresql.ENUM(
    "active",
    "inactive",
    "deleted",
    name="semester_status",
    create_type=False,
)

certificate_source = postgresql.ENUM(
    "import",
    "manual",
    name="certificate_source",
    create_type=False,
)

import_job_status = postgresql.ENUM(
    "pending",
    "running",
    "completed",
    "failed",
    name="import_job_status",
    create_type=False,
)

import_job_mode = postgresql.ENUM(
    "skip_existing",
    "replace",
    name="import_job_mode",
    create_type=False,
)


def upgrade() -> None:
    # pgcrypto for gen_random_uuid(). Safe to re-run.
    op.execute("CREATE EXTENSION IF NOT EXISTS pgcrypto")

    # Create enum types explicitly so subsequent CREATE TABLE statements
    # can reference them without trying to create them again.
    bind = op.get_bind()
    semester_status.create(bind, checkfirst=True)
    certificate_source.create(bind, checkfirst=True)
    import_job_status.create(bind, checkfirst=True)
    import_job_mode.create(bind, checkfirst=True)

    # --- semesters -----------------------------------------------------
    op.create_table(
        "semesters",
        sa.Column("id", sa.String(length=16), primary_key=True),
        sa.Column("label", sa.String(length=255), nullable=False),
        sa.Column("start_date", sa.Date(), nullable=False),
        sa.Column("end_date", sa.Date(), nullable=False),
        sa.Column(
            "status",
            semester_status,
            nullable=False,
            server_default="active",
        ),
        sa.Column(
            "is_visible",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
        sa.Column("drive_folder_id", sa.String(length=255), nullable=True),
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

    # --- public_certificates -------------------------------------------
    op.create_table(
        "public_certificates",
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
        sa.Column("dni", sa.String(length=8), nullable=False),
        sa.Column("gcs_path", sa.String(length=500), nullable=False),
        sa.Column("source", certificate_source, nullable=False),
        sa.Column(
            "is_visible",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
        sa.Column("file_size", sa.Integer(), nullable=False),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint(
            "semester_id",
            "dni",
            name="uq_public_certificates_semester_dni",
        ),
    )
    op.create_index(
        "ix_public_certificates_dni_semester",
        "public_certificates",
        ["dni", "semester_id"],
    )

    # --- import_jobs ---------------------------------------------------
    op.create_table(
        "import_jobs",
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
        sa.Column(
            "mode",
            import_job_mode,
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
            "imported_count",
            sa.Integer(),
            nullable=False,
            server_default="0",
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
        sa.Column("error_details", postgresql.JSONB, nullable=True),
        sa.Column(
            "started_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "completed_at",
            sa.TIMESTAMP(timezone=True),
            nullable=True,
        ),
    )
    op.create_index(
        "ix_import_jobs_semester_started",
        "import_jobs",
        ["semester_id", "started_at"],
    )


def downgrade() -> None:
    # Tables first (their enum columns depend on the enum types).
    op.drop_index("ix_import_jobs_semester_started", table_name="import_jobs")
    op.drop_table("import_jobs")

    op.drop_index(
        "ix_public_certificates_dni_semester",
        table_name="public_certificates",
    )
    op.drop_table("public_certificates")

    op.drop_table("semesters")

    # Enum types last.
    bind = op.get_bind()
    import_job_mode.drop(bind, checkfirst=True)
    import_job_status.drop(bind, checkfirst=True)
    certificate_source.drop(bind, checkfirst=True)
    semester_status.drop(bind, checkfirst=True)
