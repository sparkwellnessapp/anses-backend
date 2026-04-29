"""add updated_at to public_certificates

Revision ID: 002_add_updated_at_to_public_certificates
Revises: 001_initial_public_schema
Create Date: 2026-04-27

Why a DB-level trigger instead of just SQLAlchemy's onupdate:
The bulk visibility endpoint uses __table__.update() which bypasses the
ORM layer entirely, so onupdate never fires for bulk writes. The trigger
covers both the ORM path and raw SQL paths uniformly.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "002_add_cert_updated_at"
down_revision: str | None = "001_initial_public_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Add nullable first so we can backfill before adding the NOT NULL
    # constraint. Prevents failures on non-empty tables.
    op.add_column(
        "public_certificates",
        sa.Column(
            "updated_at",
            sa.TIMESTAMP(timezone=True),
            nullable=True,
        ),
    )

    # Backfill: existing rows get updated_at = created_at, not NOW(),
    # so the column value reflects when the row was actually last changed.
    op.execute("UPDATE public_certificates SET updated_at = created_at")

    # Now safe to add NOT NULL + server default for future inserts.
    op.alter_column(
        "public_certificates",
        "updated_at",
        nullable=False,
        server_default=sa.text("now()"),
    )

    # Trigger function: set updated_at = NOW() on every UPDATE.
    # Named generically so it can be reused by other tables later.
    op.execute(
        """
        CREATE OR REPLACE FUNCTION set_updated_at()
        RETURNS TRIGGER AS $$
        BEGIN
            NEW.updated_at = NOW();
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql
        """
    )

    op.execute(
        """
        CREATE TRIGGER trg_public_certificates_updated_at
        BEFORE UPDATE ON public_certificates
        FOR EACH ROW EXECUTE FUNCTION set_updated_at()
        """
    )


def downgrade() -> None:
    op.execute(
        "DROP TRIGGER IF EXISTS trg_public_certificates_updated_at "
        "ON public_certificates"
    )
    op.drop_column("public_certificates", "updated_at")
