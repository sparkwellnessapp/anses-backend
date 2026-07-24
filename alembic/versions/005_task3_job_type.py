"""Task 3: extend sign_jobs for three job types (anses_sign / caja_publish / caja_local_sign).

- Adds sign_job_type enum with three values.
- Adds job_type column (default 'anses_sign' for existing rows).
- Makes signature_ids nullable (caja_publish has no signatures).
- Adds output_zip_url for caja_local_sign ZIP download link.

Revision ID: 005_task3_job_type
Revises: 004_cc1_cc2_schema
Create Date: 2026-05-03
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "005_task3_job_type"
down_revision: str | None = "004_cc1_cc2_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

sign_job_type = postgresql.ENUM(
    "anses_sign", "caja_publish", "caja_local_sign",
    name="sign_job_type", create_type=False,
)


def upgrade() -> None:
    bind = op.get_bind()
    sign_job_type.create(bind, checkfirst=True)

    # Add job_type; existing rows are all ANSES sign jobs.
    op.add_column(
        "sign_jobs",
        sa.Column("job_type", sign_job_type, nullable=False, server_default="anses_sign"),
    )

    # Make signature_ids nullable — caja_publish does not use signatures.
    op.alter_column("sign_jobs", "signature_ids", nullable=True)

    # output_zip_url: stores the GCS signed URL for caja_local_sign completed jobs.
    # NULL for anses_sign and caja_publish.
    op.add_column(
        "sign_jobs",
        sa.Column("output_zip_url", sa.String(length=2000), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("sign_jobs", "output_zip_url")
    op.alter_column("sign_jobs", "signature_ids", nullable=False)
    op.drop_column("sign_jobs", "job_type")
    bind = op.get_bind()
    sign_job_type.drop(bind, checkfirst=True)
