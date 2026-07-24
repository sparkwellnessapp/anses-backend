"""FastAPI application factory.

Wires all the routers together, sets up CORS, error handlers, and the
lifespan hook (startup runs the stuck-job sweeper and cleanup tasks;
shutdown disposes the database engine).
"""

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.config import settings
from app.database import SessionLocal, engine
from app.errors import AppError, app_error_handler, unhandled_exception_handler
from app.routers import auth, public
from app.routers.admin import (
    certificates,
    imports,
    local_sign,
    publish_jobs,
    seal,
    semesters,
    sign_jobs,
    signatures,
)

log = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup: sweep stuck jobs + clean up expired local-sign jobs. Shutdown: close DB engine."""
    log.info("Starting anses-public-api in %s mode", settings.environment)

    try:
        from app.services.drive_importer import sweep_stuck_jobs
        swept = await sweep_stuck_jobs(SessionLocal)
        if swept:
            log.warning("Startup sweep marked %d stuck import jobs as failed", swept)
    except Exception:
        log.exception("Import stuck-job sweeper failed at startup")

    try:
        from app.services.sign_job_service import sweep_stuck_sign_jobs
        swept = await sweep_stuck_sign_jobs(SessionLocal)
        if swept:
            log.warning("Startup sweep marked %d stuck sign jobs as failed", swept)
    except Exception:
        log.exception("Sign stuck-job sweeper failed at startup")

    try:
        from app.services.local_sign_service import cleanup_expired_local_sign_jobs
        deleted = await cleanup_expired_local_sign_jobs(SessionLocal)
        if deleted:
            log.info("Startup cleanup removed %d expired caja_local_sign jobs", deleted)
    except Exception:
        log.exception("Local-sign cleanup failed at startup")

    yield

    log.info("Shutting down")
    await engine.dispose()


def create_app() -> FastAPI:
    app = FastAPI(
        title="ANSES Public Certificate Distribution API",
        description=(
            "Public-facing certificate lookup and admin management for "
            "the Argentine Consulate in Tel Aviv's survival certificates."
        ),
        version="0.1.0",
        lifespan=lifespan,
    )

    allowed_origins = [settings.frontend_url]
    if not settings.is_production:
        allowed_origins.extend(
            ["http://localhost:3000", "http://127.0.0.1:3000"]
        )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=allowed_origins,
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    app.add_exception_handler(AppError, app_error_handler)
    app.add_exception_handler(Exception, unhandled_exception_handler)

    # Routers
    app.include_router(auth.router)
    app.include_router(semesters.router)
    app.include_router(certificates.router)
    app.include_router(imports.router)
    app.include_router(signatures.router)
    app.include_router(seal.router)
    app.include_router(sign_jobs.router)
    app.include_router(local_sign.router)
    app.include_router(publish_jobs.router)
    app.include_router(public.router)

    @app.get("/health", tags=["health"])
    async def health() -> dict:
        """Cloud Run health probe target. Cheap and dependency-free."""
        return {"status": "ok", "service": "anses-public-api"}

    return app


app = create_app()
