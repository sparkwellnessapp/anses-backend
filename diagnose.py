"""One-off diagnostic: what's actually in the DB right now."""

import asyncio
from unittest import result

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.config import settings


async def main() -> None:
    engine = create_async_engine(settings.database_url)
    async with engine.connect() as conn:
        # What versions are in the shared alembic_version table?
        result = await conn.execute(text("SELECT version_num FROM alembic_version"))
        versions = [row[0] for row in result]
        print(f"alembic_version rows: {versions}")

        # Which of our repo's tables exist?
        result = await conn.execute(
            text(
                "SELECT tablename FROM pg_tables "
                "WHERE schemaname = 'public' "
                "AND tablename IN ('semesters', 'public_certificates', 'import_jobs') "
                "ORDER BY tablename"
            )
        )
        our_tables = [row[0] for row in result]
        print(f"Our tables present: {our_tables}")

        # Which of the pipeline's tables exist?
        result = await conn.execute(
            text(
                "SELECT tablename FROM pg_tables "
                "WHERE schemaname = 'public' "
                "AND tablename IN ('batches', 'signatures', 'certificates', "
                "                  'batch_citizens', 'citizen_visibility') "
                "ORDER BY tablename"
            )
        )
        pipeline_tables = [row[0] for row in result]
        print(f"Pipeline tables present: {pipeline_tables}")

        result = await conn.execute(text("SELECT version_num FROM alembic_version_public"))
        our_versions = [row[0] for row in result]
        print(f"alembic_version_public rows: {our_versions}")

    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())