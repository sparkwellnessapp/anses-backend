"""CC1+CC2: drop subfolder deps, drop unique cert constraint, add document_type,
   extend certificate_source, drop sign_job_mode and sign_jobs.mode column.

Revision ID: 004_cc1_cc2_schema
Revises: 003_add_signatures_and_sign_jobs
Create Date: 2026-05-03
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "004_cc1_cc2_schema"
down_revision: str | None = "003_add_signatures_and_sign_jobs"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

document_type_enum = postgresql.ENUM("anses", "caja", name="document_type", create_type=False)


def upgrade() -> None:
    bind = op.get_bind()

    # 1. Drop (semester_id, dni) unique constraint — multiple certs per DNI per semester allowed.
    op.drop_constraint("uq_public_certificates_semester_dni", "public_certificates", type_="unique")

    # 2. Add document_type enum and column. Default 'anses' for all existing rows.
    document_type_enum.create(bind, checkfirst=True)
    op.add_column(
        "public_certificates",
        sa.Column("document_type", document_type_enum, nullable=False, server_default="anses"),
    )

    # 3. Add 'caja_unsigned' value to the existing certificate_source enum (for Path B).
    bind.execute(sa.text("ALTER TYPE certificate_source ADD VALUE IF NOT EXISTS 'caja_unsigned'"))

    # 4. Drop sign_jobs.mode column — collision mode is removed.
    op.drop_column("sign_jobs", "mode")

    # 5. Drop sign_job_mode enum (no longer referenced by any column).
    bind.execute(sa.text("DROP TYPE IF EXISTS sign_job_mode"))


def downgrade() -> None:
    bind = op.get_bind()
    op.drop_column("public_certificates", "document_type")
    document_type_enum.drop(bind, checkfirst=True)
    op.create_unique_constraint(
        "uq_public_certificates_semester_dni", "public_certificates", ["semester_id", "dni"]
    )
    # Note: removing 'caja_unsigned' from certificate_source and re-adding sign_job_mode
    # would require a full type rebuild (ALTER TYPE DROP VALUE is not supported in PostgreSQL).
    # Downgrade is provided for schema structure only; data safety not guaranteed.
