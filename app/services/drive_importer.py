"""Google Drive → GCS import pipeline.

Recursively walks a Drive folder, downloads each PDF, validates magic
bytes and size, uploads to GCS under `public/{semester_id}/{dni}.pdf`,
and records each in `public_certificates`. Progress is flushed to the
`import_jobs` row in batches (per `settings.import_progress_flush_every_*`)
to keep DB write load bounded.

Concurrency is bounded by `settings.drive_import_concurrency` via an
asyncio.Semaphore — protects Drive's per-user quota at high batch sizes.

The Google Drive client (`googleapiclient.discovery`) is sync. We wrap
each call in `asyncio.to_thread()` so the import handler stays async-
friendly and the semaphore works.
"""

from __future__ import annotations

import asyncio
import io
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from typing import Any, Protocol

import google_auth_httplib2
import httplib2
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import settings
from app.models import ImportJob, PublicCertificate
from app.services.dni import InvalidDNIError, normalize_dni_from_filename

log = logging.getLogger(__name__)

# Drive scopes — read-only is sufficient and keeps blast radius small.
DRIVE_SCOPES = ["https://www.googleapis.com/auth/drive.readonly"]

# Drive API mimeTypes we care about.
_MIME_FOLDER = "application/vnd.google-apps.folder"
_MIME_PDF = "application/pdf"

# PDF magic bytes — first 4 bytes of any valid PDF.
_PDF_MAGIC = b"%PDF"


# ---------------------------------------------------------------------
# Drive client builder
# ---------------------------------------------------------------------


def get_drive_credentials() -> Any:
    """Return ADC credentials scoped for Drive read-only.

    Uses Application Default Credentials (Cloud Run runtime SA, or locally
    the file at GOOGLE_APPLICATION_CREDENTIALS / gcloud default). The Drive
    folder must be explicitly shared with the service account email — IAM
    alone is not sufficient for Drive.

    Returns raw credentials rather than a built service so callers can
    construct per-call Http instances for thread-safe concurrent downloads.
    """
    from google.auth import default as google_auth_default

    credentials, _ = google_auth_default(scopes=DRIVE_SCOPES)
    return credentials


# ---------------------------------------------------------------------
# Discovery — recursive folder walk
# ---------------------------------------------------------------------


async def _list_folder(drive_service: Any, folder_id: str) -> list[dict]:
    """Return all immediate children of a Drive folder (paginated).

    Each entry has keys: id, name, mimeType. We don't request size or
    md5Checksum here because the listing call is per-page and adding
    fields multiplies bandwidth; we fetch metadata as needed during
    download instead.
    """
    children: list[dict] = []
    page_token: str | None = None

    def _do_call(token: str | None) -> dict:
        return (
            drive_service.files()
            .list(
                q=f"'{folder_id}' in parents and trashed=false",
                fields="nextPageToken, files(id, name, mimeType)",
                pageToken=token,
                pageSize=1000,
                supportsAllDrives=True,
                includeItemsFromAllDrives=True,
            )
            .execute()
        )

    while True:
        resp = await asyncio.to_thread(_do_call, page_token)
        children.extend(resp.get("files", []))
        page_token = resp.get("nextPageToken")
        if not page_token:
            break

    return children


async def discover_pdfs(drive_service: Any, root_folder_id: str) -> list[dict]:
    """Recursively walk a folder, returning all PDF file descriptors.

    Returns a flat list of {id, name} dicts for every PDF found anywhere
    in the subtree. Subfolders are traversed but not returned.

    Iterative BFS rather than recursive — keeps the call stack flat and
    easier to reason about even though the trees here are shallow.
    """
    queue: list[str] = [root_folder_id]
    pdfs: list[dict] = []

    while queue:
        folder_id = queue.pop(0)
        children = await _list_folder(drive_service, folder_id)
        for child in children:
            mime = child.get("mimeType", "")
            if mime == _MIME_FOLDER:
                queue.append(child["id"])
            elif mime == _MIME_PDF:
                pdfs.append({"id": child["id"], "name": child["name"]})
            # else: ignore non-PDF non-folder files (Drive can have
            # Google Docs, etc.; not relevant to us)

    return pdfs


# ---------------------------------------------------------------------
# Single-file download
# ---------------------------------------------------------------------


def _download_pdf_sync(credentials: Any, file_id: str) -> bytes:
    """Build a fresh Drive service and download one file's bytes.

    httplib2.Http is NOT thread-safe — its internal SSL connection is shared
    state. Building a fresh Http + AuthorizedHttp + Drive service per call
    ensures each asyncio.to_thread worker has its own connection; no TLS
    data corruption under concurrent downloads.
    """
    http = httplib2.Http()
    authorized_http = google_auth_httplib2.AuthorizedHttp(credentials, http=http)
    service = build("drive", "v3", http=authorized_http, cache_discovery=False)
    request = service.files().get_media(fileId=file_id, supportsAllDrives=True)
    buf = io.BytesIO()
    downloader = MediaIoBaseDownload(buf, request)
    done = False
    while not done:
        _, done = downloader.next_chunk()
    return buf.getvalue()


async def download_pdf(credentials: Any, file_id: str) -> bytes:
    return await asyncio.to_thread(_download_pdf_sync, credentials, file_id)


# ---------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------


class PDFValidationError(ValueError):
    """Raised when downloaded bytes don't look like a real PDF."""


def validate_pdf_bytes(data: bytes) -> None:
    """Reject obviously bad payloads early.

    Catches:
      - Drive returning empty/truncated content silently
      - Wrong file type (e.g., a Google Doc rendered as something else)
      - Suspiciously oversized files (likely a different document type)
    """
    if len(data) < settings.pdf_min_bytes:
        raise PDFValidationError(
            f"PDF too small ({len(data)} bytes; min {settings.pdf_min_bytes})"
        )
    if len(data) > settings.pdf_max_bytes:
        raise PDFValidationError(
            f"PDF too large ({len(data)} bytes; max {settings.pdf_max_bytes})"
        )
    if not data.startswith(_PDF_MAGIC):
        raise PDFValidationError("File does not start with %PDF magic bytes")


# ---------------------------------------------------------------------
# Importer
# ---------------------------------------------------------------------


class GCSUploader(Protocol):
    """The GCS upload capability the importer needs.

    Abstracted as a Protocol so unit tests can inject a fake without
    standing up a real bucket.
    """

    def __call__(self, gcs_path: str, data: bytes, content_type: str = ...) -> None:
        ...


class GCSExistsCheck(Protocol):
    def __call__(self, gcs_path: str) -> bool: ...


class DriveImporter:
    """Run a single Drive → GCS import job.

    Construct one per job. The same instance shouldn't be reused across
    jobs — counters and timing are per-job.
    """

    def __init__(
        self,
        *,
        credentials: Any,
        gcs_upload: GCSUploader | None = None,
        gcs_exists: GCSExistsCheck | None = None,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        self._credentials = credentials
        # One shared service for sequential folder-listing (BFS calls are never
        # concurrent, so sharing one Http instance here is safe).
        self._discovery_service = build(
            "drive", "v3", credentials=credentials, cache_discovery=False
        )
        if gcs_upload is None:
            from app.services.gcs_client import upload_bytes

            gcs_upload = upload_bytes
        if gcs_exists is None:
            from app.services.gcs_client import object_exists

            gcs_exists = object_exists
        self._gcs_upload = gcs_upload
        self._gcs_exists = gcs_exists
        self._session_factory = session_factory

        # Concurrency control — bounded by config to protect Drive quota.
        self._semaphore = asyncio.Semaphore(settings.drive_import_concurrency)

        # In-memory counters; flushed periodically.
        self._imported = 0
        self._skipped = 0
        self._errored = 0
        self._errors: list[dict] = []
        self._counters_lock = asyncio.Lock()
        self._last_flush_time = time.monotonic()
        self._unflushed_files = 0

    # ------------------------------------------------------------------
    # Top-level entry point
    # ------------------------------------------------------------------

    async def run(self, job_id: uuid.UUID) -> None:
        """Execute the import job to completion.

        Reads the job row to learn its parameters, transitions to
        'running', does the work, transitions to 'completed' or 'failed'.
        Never raises — all errors are captured into the job row.
        """
        try:
            job = await self._mark_running(job_id)
            if job is None:
                log.error("Import job %s vanished before run could start", job_id)
                return

            log.info(
                "Starting import job %s (semester=%s, folder=%s, mode=%s)",
                job_id,
                job.semester_id,
                job.drive_folder_id,
                job.mode,
            )

            pdfs = await discover_pdfs(self._discovery_service, job.drive_folder_id)
            await self._set_total_files(job_id, len(pdfs))
            log.info("Job %s discovered %d PDFs", job_id, len(pdfs))

            await self._process_all(
                job_id=job_id,
                semester_id=job.semester_id,
                pdfs=pdfs,
                mode=job.mode,
            )

            await self._mark_completed(job_id)
            log.info(
                "Job %s completed: imported=%d skipped=%d errors=%d",
                job_id,
                self._imported,
                self._skipped,
                self._errored,
            )
        except Exception:
            log.exception("Import job %s failed catastrophically", job_id)
            await self._mark_failed(job_id, "Unhandled error during import")

    # ------------------------------------------------------------------
    # Per-file pipeline
    # ------------------------------------------------------------------

    async def _process_all(
        self,
        *,
        job_id: uuid.UUID,
        semester_id: str,
        pdfs: list[dict],
        mode: str,
    ) -> None:
        """Process every discovered PDF. Bounded concurrency."""

        async def _wrapped(pdf: dict) -> None:
            async with self._semaphore:
                await self._process_one(
                    job_id=job_id,
                    semester_id=semester_id,
                    pdf=pdf,
                    mode=mode,
                )

        # asyncio.gather with return_exceptions=False would let one
        # failure cancel the rest. We want resilience: log per-file
        # errors and continue. _process_one swallows its own exceptions
        # and records them via the error path.
        await asyncio.gather(*(_wrapped(p) for p in pdfs))

        # Final flush to capture any residual progress.
        await self._flush_progress(job_id, force=True)

    async def _process_one(
        self,
        *,
        job_id: uuid.UUID,
        semester_id: str,
        pdf: dict,
        mode: str,
    ) -> None:
        """Single-file pipeline: parse → maybe-skip → download → validate
        → upload → record. Errors are accumulated, not raised."""
        filename = pdf["name"]
        file_id = pdf["id"]

        try:
            try:
                dni = normalize_dni_from_filename(filename)
            except InvalidDNIError as exc:
                await self._record_error(
                    filename=filename, dni=None, error=f"invalid_dni: {exc}"
                )
                await self._maybe_flush(job_id)
                return

            gcs_path = f"public/{semester_id}/{dni}.pdf"

            # skip_existing: short-circuit before downloading at all.
            # The check is a single GCS HEAD; cheap.
            if mode == "skip_existing":
                exists_in_gcs = await asyncio.to_thread(self._gcs_exists, gcs_path)
                if exists_in_gcs:
                    # Best-effort: verify a DB row exists too. If GCS
                    # has the file but the DB doesn't, we want to add
                    # the DB row. (Crash-recovery scenario.)
                    has_db_row = await self._has_db_row(semester_id, dni)
                    if has_db_row:
                        await self._record_skipped()
                        await self._maybe_flush(job_id)
                        return
                    # else: fall through to insert — but we still want
                    # to know the file size; cheaper to re-download
                    # than fetch GCS metadata.

            data = await download_pdf(self._credentials, file_id)

            try:
                validate_pdf_bytes(data)
            except PDFValidationError as exc:
                await self._record_error(
                    filename=filename, dni=dni, error=f"invalid_pdf: {exc}"
                )
                await self._maybe_flush(job_id)
                return

            await asyncio.to_thread(
                self._gcs_upload, gcs_path, data, "application/pdf"
            )

            await self._upsert_certificate(
                semester_id=semester_id,
                dni=dni,
                gcs_path=gcs_path,
                file_size=len(data),
                mode=mode,
            )

            await self._record_imported()
        except Exception as exc:
            log.exception("Unexpected error processing %s", filename)
            await self._record_error(
                filename=filename,
                dni=None,
                error=f"unexpected: {type(exc).__name__}: {exc}",
            )

        await self._maybe_flush(job_id)

    # ------------------------------------------------------------------
    # DB writes — counters and certificate rows
    # ------------------------------------------------------------------

    async def _has_db_row(self, semester_id: str, dni: str) -> bool:
        async with self._session_factory() as session:
            stmt = select(PublicCertificate.id).where(
                PublicCertificate.semester_id == semester_id,
                PublicCertificate.dni == dni,
            )
            result = await session.execute(stmt)
            return result.scalar_one_or_none() is not None

    async def _upsert_certificate(
        self,
        *,
        semester_id: str,
        dni: str,
        gcs_path: str,
        file_size: int,
        mode: str,
    ) -> None:
        """Insert (or replace, if mode='replace') a certificate row.

        On replace, we delete and re-insert rather than UPDATE — keeps
        the existing UNIQUE(semester_id, dni) semantics and means
        downstream code never sees a half-updated row.
        """
        async with self._session_factory() as session:
            existing_stmt = select(PublicCertificate).where(
                PublicCertificate.semester_id == semester_id,
                PublicCertificate.dni == dni,
            )
            result = await session.execute(existing_stmt)
            existing = result.scalar_one_or_none()

            if existing is not None:
                if mode == "replace":
                    await session.delete(existing)
                    await session.flush()
                else:
                    # skip_existing path that fell through because GCS had
                    # the file but DB didn't — that's only possible if the
                    # `existing` lookup raced. Treat as already-imported.
                    return

            cert = PublicCertificate(
                semester_id=semester_id,
                dni=dni,
                gcs_path=gcs_path,
                source="import",
                is_visible=True,
                file_size=file_size,
            )
            session.add(cert)
            await session.commit()

    async def _record_imported(self) -> None:
        async with self._counters_lock:
            self._imported += 1
            self._unflushed_files += 1

    async def _record_skipped(self) -> None:
        async with self._counters_lock:
            self._skipped += 1
            self._unflushed_files += 1

    async def _record_error(
        self, *, filename: str, dni: str | None, error: str
    ) -> None:
        async with self._counters_lock:
            self._errored += 1
            self._unflushed_files += 1
            self._errors.append(
                {"filename": filename, "dni": dni, "error": error}
            )

    # ------------------------------------------------------------------
    # Progress flushing — batched DB writes
    # ------------------------------------------------------------------

    async def _maybe_flush(self, job_id: uuid.UUID) -> None:
        """Flush counters to the import_jobs row if either threshold met."""
        async with self._counters_lock:
            files_threshold = (
                self._unflushed_files >= settings.import_progress_flush_every_files
            )
            time_threshold = (
                time.monotonic() - self._last_flush_time
                >= settings.import_progress_flush_every_seconds
            )
            if not (files_threshold or time_threshold):
                return
            should_flush = True

        if should_flush:
            await self._flush_progress(job_id)

    async def _flush_progress(
        self, job_id: uuid.UUID, *, force: bool = False
    ) -> None:
        """Write current counters to the import_jobs row.

        Uses a fresh session so it doesn't hold up the per-file workers.
        """
        async with self._counters_lock:
            snapshot_imported = self._imported
            snapshot_skipped = self._skipped
            snapshot_errored = self._errored
            snapshot_errors = list(self._errors)
            self._unflushed_files = 0
            self._last_flush_time = time.monotonic()

        async with self._session_factory() as session:
            job = await session.get(ImportJob, job_id)
            if job is None:
                return
            job.imported_count = snapshot_imported
            job.skipped_count = snapshot_skipped
            job.error_count = snapshot_errored
            if snapshot_errors:
                job.error_details = snapshot_errors
            await session.commit()

    # ------------------------------------------------------------------
    # Job state transitions
    # ------------------------------------------------------------------

    async def _mark_running(self, job_id: uuid.UUID) -> ImportJob | None:
        async with self._session_factory() as session:
            job = await session.get(ImportJob, job_id)
            if job is None:
                return None
            job.status = "running"
            await session.commit()
            await session.refresh(job)
            return job

    async def _set_total_files(self, job_id: uuid.UUID, total: int) -> None:
        async with self._session_factory() as session:
            job = await session.get(ImportJob, job_id)
            if job is None:
                return
            job.total_files = total
            await session.commit()

    async def _mark_completed(self, job_id: uuid.UUID) -> None:
        await self._flush_progress(job_id, force=True)
        async with self._session_factory() as session:
            job = await session.get(ImportJob, job_id)
            if job is None:
                return
            job.status = "completed"
            job.completed_at = datetime.now(timezone.utc).replace(tzinfo=None)
            await session.commit()

    async def _mark_failed(self, job_id: uuid.UUID, reason: str) -> None:
        async with self._session_factory() as session:
            job = await session.get(ImportJob, job_id)
            if job is None:
                return
            job.status = "failed"
            job.completed_at = datetime.now(timezone.utc).replace(tzinfo=None)
            existing_errors = list(job.error_details or [])
            existing_errors.append({"error": reason})
            job.error_details = existing_errors
            await session.commit()


# ---------------------------------------------------------------------
# Stuck-job sweeper — runs on app startup
# ---------------------------------------------------------------------


async def sweep_stuck_jobs(session_factory: async_sessionmaker[AsyncSession]) -> int:
    """Find and fail stale 'running' and orphaned 'pending' import_jobs.

    Called on app startup. Closes the orphan-job loophole when an
    instance dies mid-import: the next instance to boot will mark stale
    jobs as failed, the admin sees the failure in the UI, can retry
    with skip_existing (which resumes cleanly).

    'pending' is swept on a much shorter clock — see the note on
    `stuck_pending_job_threshold_minutes` in app/config.py.

    Returns the number of jobs swept.
    """
    from datetime import timedelta

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    running_cutoff = now - timedelta(minutes=settings.stuck_job_threshold_minutes)
    pending_cutoff = now - timedelta(
        minutes=settings.stuck_pending_job_threshold_minutes
    )
    swept = 0
    async with session_factory() as session:
        stmt = select(ImportJob).where(
            or_(
                and_(
                    ImportJob.status == "running",
                    ImportJob.started_at < running_cutoff,
                ),
                and_(
                    ImportJob.status == "pending",
                    ImportJob.started_at < pending_cutoff,
                ),
            )
        )
        result = await session.execute(stmt)
        for job in result.scalars().all():
            minutes = (
                settings.stuck_job_threshold_minutes
                if job.status == "running"
                else settings.stuck_pending_job_threshold_minutes
            )
            existing_errors = list(job.error_details or [])
            existing_errors.append(
                {
                    "error": (
                        f"Job marked failed by stuck-job sweeper "
                        f"({job.status} > {minutes} min)"
                    )
                }
            )
            job.error_details = existing_errors
            job.status = "failed"
            job.completed_at = now
            swept += 1
        if swept > 0:
            await session.commit()
            log.warning("Stuck-job sweeper marked %d jobs as failed", swept)
    return swept
