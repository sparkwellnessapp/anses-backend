"""Admin import job routes.

Triggers Drive → GCS imports as background tasks (FastAPI's BackgroundTasks).
Per Q1, we hold a semester-level lock: a new import for a semester is
rejected with 409 if one is already running for that semester.
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import require_admin
from app.database import SessionLocal, get_session
from app.errors import ConflictError, NotFoundError
from app.models import ImportJob, Semester
from app.schemas.import_job import ImportJobResponse, ImportTriggerRequest

router = APIRouter(
    prefix="/api/admin",
    tags=["admin", "imports"],
    dependencies=[Depends(require_admin)],
)


async def _run_import_job(job_id: uuid.UUID) -> None:
    """Module-level coroutine kicked off as a BackgroundTask.

    Builds a Drive service and an importer, then runs the job. Uses
    its own SessionLocal — must NOT share the request's session, which
    closes when the request returns.
    """
    # Late imports keep the request hot path light and avoid pulling
    # google-api-python-client into modules that don't need it.
    from app.services.drive_importer import DriveImporter, build_drive_service

    drive_service = build_drive_service()
    importer = DriveImporter(
        drive_service=drive_service,
        session_factory=SessionLocal,
    )
    await importer.run(job_id)


@router.post(
    "/semesters/{semester_id}/import",
    response_model=ImportJobResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def trigger_import(
    semester_id: str,
    body: ImportTriggerRequest,
    background_tasks: BackgroundTasks,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> ImportJobResponse:
    """Start a new Drive → GCS import for the given semester.

    Rejects if the semester doesn't exist or another import is already
    running for it. Returns the created ImportJob row immediately;
    actual work runs in the background.
    """
    sem = await session.get(Semester, semester_id)
    if sem is None:
        raise NotFoundError(f"Semester {semester_id!r} not found")

    # Semester-level lock: reject if another import is in flight for this
    # semester. Prevents accidental self-DoS via double-clicking the
    # admin button or impatient retries before the first job finishes.
    in_flight_stmt = (
        select(ImportJob.id)
        .where(
            ImportJob.semester_id == semester_id,
            ImportJob.status.in_(("pending", "running")),
        )
        .limit(1)
    )
    in_flight = (await session.execute(in_flight_stmt)).scalar_one_or_none()
    if in_flight is not None:
        raise ConflictError(
            f"An import is already in progress for semester {semester_id}",
            code="import_in_progress",
        )

    job = ImportJob(
        semester_id=semester_id,
        drive_folder_id=body.drive_folder_id,
        mode=body.mode,
        status="pending",
    )
    session.add(job)

    # Optionally update the semester's drive_folder_id to remember the
    # last folder used for this semester.
    sem.drive_folder_id = body.drive_folder_id

    await session.commit()
    await session.refresh(job)

    # Schedule background work. FastAPI runs this AFTER the response
    # is sent, but in the same instance.
    background_tasks.add_task(_run_import_job, job.id)

    return ImportJobResponse.model_validate(job)


@router.get("/import-jobs/{job_id}", response_model=ImportJobResponse)
async def get_import_job(
    job_id: uuid.UUID,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> ImportJobResponse:
    """Poll an import job's status.

    Frontend polls this every ~2 seconds until status ∈ {completed, failed}.
    """
    job = await session.get(ImportJob, job_id)
    if job is None:
        raise NotFoundError(f"Import job {job_id} not found")
    return ImportJobResponse.model_validate(job)


@router.get(
    "/semesters/{semester_id}/import-jobs",
    response_model=list[ImportJobResponse],
)
async def list_import_jobs_for_semester(
    semester_id: str,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> list[ImportJobResponse]:
    """All import jobs for a semester, newest first."""
    stmt = (
        select(ImportJob)
        .where(ImportJob.semester_id == semester_id)
        .order_by(ImportJob.started_at.desc())
    )
    rows = (await session.execute(stmt)).scalars().all()
    return [ImportJobResponse.model_validate(r) for r in rows]
