"""Lock down the public schema against Supabase's PostgREST API.

Supabase exposes the `public` schema over PostgREST at
`https://<ref>.supabase.co/rest/v1/`, reachable by anyone holding the
project's `anon` key — which is a public, browser-embeddable token, not a
secret. Supabase's stock default privileges had granted ALL on every table
in `public` to `anon` and `authenticated`, and no table had RLS enabled, so
that endpoint offered full read/write on `password_reset_tokens`,
`certificates`, and everything else.

This backend does not use PostgREST or supabase-js at all — it connects as
the `postgres` role over the pooler. `postgres` has the BYPASSRLS attribute,
so enabling RLS here does not affect application queries.

Two mechanisms, because neither alone is sufficient:

  - ENABLE ROW LEVEL SECURITY with zero policies makes SELECT/INSERT/
    UPDATE/DELETE return or affect no rows for non-bypassing roles.
  - REVOKE, because RLS does *not* govern TRUNCATE. With RLS on but the
    grant left in place, `anon` could still TRUNCATE any table. RLS also
    does not govern REFERENCES or TRIGGER.

The ALTER DEFAULT PRIVILEGES statements are the durable part: without them
the next migration that runs CREATE TABLE re-opens the hole for that table.

Revision ID: 008_enable_rls
Revises: 007_unique_active_semester
"""

from collections.abc import Sequence

from alembic import op

revision: str = "008_enable_rls"
down_revision: str | None = "007_unique_active_semester"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Every table in `public`, including the two Alembic bookkeeping tables,
# which are equally exposed and equally truncatable.
TABLES = (
    "alembic_version",
    "alembic_version_public",
    "batch_citizens",
    "batches",
    "certificates",
    "citizen_visibility",
    "consul_signatures",
    "import_jobs",
    "password_reset_tokens",
    "public_certificates",
    "semesters",
    "sign_jobs",
    "signatures",
)

# `service_role` is deliberately left alone: it already bypasses RLS and is
# what Supabase's own tooling authenticates as.
EXPOSED_ROLES = ("anon", "authenticated")


def upgrade() -> None:
    for table in TABLES:
        op.execute(f'ALTER TABLE public."{table}" ENABLE ROW LEVEL SECURITY')
        for role in EXPOSED_ROLES:
            op.execute(f'REVOKE ALL ON public."{table}" FROM {role}')

    # Close the door for tables created by future migrations.
    for role in EXPOSED_ROLES:
        op.execute(
            f"ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA public "
            f"REVOKE ALL ON TABLES FROM {role}"
        )
        op.execute(
            f"ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA public "
            f"REVOKE ALL ON SEQUENCES FROM {role}"
        )


def downgrade() -> None:
    for role in EXPOSED_ROLES:
        op.execute(
            f"ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA public "
            f"GRANT ALL ON SEQUENCES TO {role}"
        )
        op.execute(
            f"ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA public "
            f"GRANT ALL ON TABLES TO {role}"
        )

    for table in TABLES:
        for role in EXPOSED_ROLES:
            op.execute(f'GRANT ALL ON public."{table}" TO {role}')
        op.execute(f'ALTER TABLE public."{table}" DISABLE ROW LEVEL SECURITY')
