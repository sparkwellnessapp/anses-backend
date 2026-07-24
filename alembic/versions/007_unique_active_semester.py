"""Partial unique index: at most one active semester.

Enforces the application-level invariant "only one semester may have
status='active' at a time" at the database level. Without this index
the invariant relied entirely on SemesterService logic; with it, a bug
or concurrent request that would create a second active semester instead
gets a DB error.

Revision ID: 007_unique_active_semester
Revises: 006_password_reset_tokens
Create Date: 2026-05-03
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "007_unique_active_semester"
down_revision: str | None = "006_password_reset_tokens"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index(
        "uq_semesters_one_active",
        "semesters",
        ["status"],
        unique=True,
        postgresql_where=sa.text("status = 'active'"),
    )


def downgrade() -> None:
    op.drop_index("uq_semesters_one_active", table_name="semesters")
