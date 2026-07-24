"""Sign job orchestrator — Path C (ANSES sign and publish).

Manages the full lifecycle of a sign-and-upload job:
  preview  → sync check: validates Drive folder, returns a preview card
             for the admin to review (no DB writes)
  submit   → creates a sign_jobs row, fires the background runner
  run      → background coroutine: sign → GCS → Drive → DB, per cert

Step ordering invariant: GCS upload → Drive upload → DB insert.
A row in public_certificates implies all three destinations succeeded.
On Drive failure the GCS upload is orphaned (the cert appears in
error_details and can be re-run), but no DB row is ever written.

Architecture mirrors DriveImporter:
  - Sequential per-file processing (rotation index is ordering-sensitive)
  - Progress flushed to DB every N files or T seconds, whichever fires first
  - Same four-state lifecycle as ImportJob (pending → running → completed/failed)
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import settings
from app.models import PublicCertificate, SignJob, Signature
from app.schemas.sign_job import RotationEntry, SignJobPreviewResponse
from app.services import background, drive_uploader, gcs_client, pdf_signer
from app.services.dni import InvalidDNIError, normalize_dni_from_filename

log = logging.getLogger(__name__)


class SignJobService:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        credentials: Any,
    ) -> None:
        self._session_factory = session_factory
        self._credentials = credentials

    # ------------------------------------------------------------------
    # Preview (no DB/GCS writes)
    # ------------------------------------------------------------------

    async def preview(
        self,
        *,
        semester_id: str,
        pdf_files: list[tuple[str, bytes]],
        signature_ids: list[str],
        drive_folder_id: str,
    ) -> SignJobPreviewResponse:
        """Compute a preview summary without any side effects."""
        # Count valid DNIs from filenames.
        file_count = 0
        for filename, _ in pdf_files:
            try:
                normalize_dni_from_filename(filename)
                file_count += 1
            except InvalidDNIError:
                pass

        # Validate Drive folder.
        folder_valid, folder_writable, folder_name = await asyncio.to_thread(
            drive_uploader.validate_folder, self._credentials, drive_folder_id
        )

        # Compute expected rotation breakdown.
        rotation_breakdown = await self._rotation_breakdown(
            signature_ids=signature_ids, cert_count=file_count
        )

        return SignJobPreviewResponse(
            file_count=file_count,
            rotation_breakdown=rotation_breakdown,
            drive_folder_name=folder_name,
            drive_folder_valid=folder_valid,
            drive_folder_writable=folder_writable,
        )

    async def _rotation_breakdown(
        self, *, signature_ids: list[str], cert_count: int
    ) -> list[RotationEntry]:
        if not signature_ids or cert_count == 0:
            return []

        async with self._session_factory() as session:
            stmt = select(Signature).where(
                Signature.id.in_([uuid.UUID(sid) for sid in signature_ids])
            )
            result = await session.execute(stmt)
            name_map = {str(row.id): row.name for row in result.scalars().all()}

        s = len(signature_ids)
        base, extra = divmod(cert_count, s)
        return [
            RotationEntry(
                signature_id=sid,
                signature_name=name_map.get(sid, sid),
                count=base + (1 if i < extra else 0),
            )
            for i, sid in enumerate(signature_ids)
        ]

    # ------------------------------------------------------------------
    # Submit
    # ------------------------------------------------------------------

    async def submit(
        self,
        *,
        semester_id: str,
        pdf_files: list[tuple[str, bytes]],
        signature_ids: list[str],
        drive_folder_id: str,
    ) -> SignJob:
        """Create a sign_jobs row and fire the background runner."""
        # Rotation order is fixed at submission time and stored in the DB.
        rotation = random.sample(signature_ids, k=len(signature_ids))

        async with self._session_factory() as session:
            job = SignJob(
                semester_id=semester_id,
                drive_folder_id=drive_folder_id,
                signature_ids=rotation,
                status="pending",
                total_files=len(pdf_files),
            )
            session.add(job)
            await session.commit()
            await session.refresh(job)
            job_id = job.id

        background.spawn(
            self._run_background(job_id, pdf_files), name=f"sign-{job_id}"
        )
        return job

    # ------------------------------------------------------------------
    # Background runner
    # ------------------------------------------------------------------

    async def _run_background(
        self, job_id: uuid.UUID, pdf_files: list[tuple[str, bytes]]
    ) -> None:
        try:
            job = await self._mark_running(job_id)
            if job is None:
                log.error("Sign job %s vanished before run could start", job_id)
                return

            log.info(
                "Starting sign job %s (semester=%s folder=%s files=%d)",
                job_id,
                job.semester_id,
                job.drive_folder_id,
                len(pdf_files),
            )

            seal_png = await asyncio.to_thread(
                gcs_client.download_bytes, settings.seal_gcs_path
            )
            sig_pngs = await self._load_signature_pngs(job.signature_ids)

            # Snapshot existing PDFs in the destination folder for collision detection.
            folder_snapshot = await asyncio.to_thread(
                drive_uploader.list_files_in_folder, self._credentials, job.drive_folder_id
            )
            folder_index: dict[str, str] = {f["name"]: f["id"] for f in folder_snapshot}

            signed = errored = 0
            skipped = 0  # always-append mode: skipped is always 0
            errors: list[dict] = []
            sig_idx = 0
            last_flush_t = time.monotonic()
            unflushed = 0

            for filename, pdf_bytes in pdf_files:
                try:
                    try:
                        dni = normalize_dni_from_filename(filename)
                    except InvalidDNIError as exc:
                        errors.append(
                            {"filename": filename, "dni": None, "error": f"invalid_dni: {exc}"}
                        )
                        errored += 1
                        unflushed += 1
                        last_flush_t, unflushed = await _maybe_flush(
                            self, job_id, signed, skipped, errored, errors,
                            last_flush_t, unflushed,
                        )
                        continue

                    # Assign next signature from rotation (do not advance index yet).
                    sig_uuid = job.signature_ids[sig_idx % len(job.signature_ids)]
                    sig_png = sig_pngs.get(sig_uuid)
                    if sig_png is None:
                        errors.append(
                            {"filename": filename, "dni": dni, "error": "signature_not_found"}
                        )
                        errored += 1
                        unflushed += 1
                        last_flush_t, unflushed = await _maybe_flush(
                            self, job_id, signed, skipped, errored, errors,
                            last_flush_t, unflushed,
                        )
                        continue

                    # Sign.
                    try:
                        signed_pdf = await asyncio.to_thread(
                            pdf_signer.stamp_pdf,
                            pdf_bytes,
                            signature_png=sig_png,
                            seal_png=seal_png,
                            document_type="anses",
                        )
                    except Exception as exc:
                        errors.append(
                            {"filename": filename, "dni": dni, "error": f"sign_error: {exc}"}
                        )
                        errored += 1
                        unflushed += 1
                        last_flush_t, unflushed = await _maybe_flush(
                            self, job_id, signed, skipped, errored, errors,
                            last_flush_t, unflushed,
                        )
                        continue

                    # Rotation index advances only after a successful sign.
                    sig_idx += 1

                    # Always-append: ANSES certs use {dni}-anses.pdf with collision suffix.
                    drive_filename = f"{dni}-anses.pdf"
                    upload_name = drive_uploader._next_append_name(
                        set(folder_index.keys()), drive_filename
                    )

                    # 1. GCS upload.
                    gcs_path = f"public/{job.semester_id}/{upload_name}"
                    await asyncio.to_thread(
                        gcs_client.upload_bytes, gcs_path, signed_pdf, "application/pdf"
                    )

                    # 2. Drive upload — must succeed before the DB row is written.
                    try:
                        new_drive_id = await asyncio.to_thread(
                            drive_uploader.upload_pdf,
                            self._credentials,
                            folder_id=job.drive_folder_id,
                            filename=upload_name,
                            pdf_bytes=signed_pdf,
                        )
                    except drive_uploader.DriveUploadError as exc:
                        errors.append(
                            {"filename": filename, "dni": dni, "error": f"drive_error: {exc}"}
                        )
                        errored += 1
                        unflushed += 1
                        last_flush_t, unflushed = await _maybe_flush(
                            self, job_id, signed, skipped, errored, errors,
                            last_flush_t, unflushed,
                        )
                        continue

                    folder_index[upload_name] = new_drive_id

                    # 3. DB insert — only after both GCS and Drive have succeeded.
                    await self._insert_cert(
                        semester_id=job.semester_id,
                        dni=dni,
                        gcs_path=gcs_path,
                        file_size=len(signed_pdf),
                    )

                    signed += 1
                    unflushed += 1

                except Exception as exc:
                    log.exception(
                        "Unexpected error in sign job %s processing %s", job_id, filename
                    )
                    errors.append(
                        {
                            "filename": filename,
                            "dni": None,
                            "error": f"unexpected: {type(exc).__name__}: {exc}",
                        }
                    )
                    errored += 1
                    unflushed += 1

                last_flush_t, unflushed = await _maybe_flush(
                    self, job_id, signed, skipped, errored, errors, last_flush_t, unflushed
                )

            await self._flush_progress(job_id, signed, skipped, errored, errors)
            await self._mark_completed(job_id)
            log.info(
                "Sign job %s done: signed=%d errors=%d",
                job_id,
                signed,
                errored,
            )
        except Exception:
            log.exception("Sign job %s failed catastrophically", job_id)
            await self._mark_failed(job_id, "Unhandled error during sign job")

    # ------------------------------------------------------------------
    # DB helpers
    # ------------------------------------------------------------------

    async def _load_signature_pngs(
        self, signature_ids: list[str]
    ) -> dict[str, bytes]:
        """Fetch all needed signature PNGs from GCS. Returns {uuid_str: bytes}."""
        async with self._session_factory() as session:
            stmt = select(Signature).where(
                Signature.id.in_([uuid.UUID(sid) for sid in signature_ids])
            )
            result = await session.execute(stmt)
            sigs = result.scalars().all()

        pngs: dict[str, bytes] = {}
        for sig in sigs:
            data = await asyncio.to_thread(gcs_client.download_bytes, sig.gcs_path)
            pngs[str(sig.id)] = data
        return pngs

    async def _insert_cert(
        self,
        *,
        semester_id: str,
        dni: str,
        gcs_path: str,
        file_size: int,
    ) -> None:
        async with self._session_factory() as session:
            session.add(
                PublicCertificate(
                    semester_id=semester_id,
                    dni=dni,
                    gcs_path=gcs_path,
                    source="signed",
                    document_type="anses",
                    is_visible=True,
                    file_size=file_size,
                )
            )
            await session.commit()

    async def _flush_progress(
        self,
        job_id: uuid.UUID,
        signed: int,
        skipped: int,
        errored: int,
        errors: list[dict],
    ) -> None:
        async with self._session_factory() as session:
            job = await session.get(SignJob, job_id)
            if job is None:
                return
            job.signed_count = signed
            job.skipped_count = skipped
            job.error_count = errored
            if errors:
                job.error_details = list(errors)
            await session.commit()

    async def _mark_running(self, job_id: uuid.UUID) -> SignJob | None:
        async with self._session_factory() as session:
            job = await session.get(SignJob, job_id)
            if job is None:
                return None
            job.status = "running"
            await session.commit()
            await session.refresh(job)
            return job

    async def _mark_completed(self, job_id: uuid.UUID) -> None:
        async with self._session_factory() as session:
            job = await session.get(SignJob, job_id)
            if job is None:
                return
            job.status = "completed"
            job.completed_at = datetime.now(timezone.utc).replace(tzinfo=None)
            await session.commit()

    async def _mark_failed(self, job_id: uuid.UUID, reason: str) -> None:
        async with self._session_factory() as session:
            job = await session.get(SignJob, job_id)
            if job is None:
                return
            job.status = "failed"
            job.completed_at = datetime.now(timezone.utc).replace(tzinfo=None)
            existing = list(job.error_details or [])
            existing.append({"error": reason})
            job.error_details = existing
            await session.commit()


# ------------------------------------------------------------------
# Flush helper (module-level to avoid `self` dance in the loop)
# ------------------------------------------------------------------


async def _maybe_flush(
    svc: SignJobService,
    job_id: uuid.UUID,
    signed: int,
    skipped: int,
    errored: int,
    errors: list[dict],
    last_flush_t: float,
    unflushed: int,
) -> tuple[float, int]:
    files_ok = unflushed >= settings.import_progress_flush_every_files
    time_ok = time.monotonic() - last_flush_t >= settings.import_progress_flush_every_seconds
    if files_ok or time_ok:
        await svc._flush_progress(job_id, signed, skipped, errored, errors)
        return time.monotonic(), 0
    return last_flush_t, unflushed


# ------------------------------------------------------------------
# Stuck-job sweeper — called on app startup
# ------------------------------------------------------------------


async def sweep_stuck_sign_jobs(
    session_factory: async_sessionmaker[AsyncSession],
) -> int:
    """Mark stale 'running' and orphaned 'pending' sign jobs as failed.

    'pending' matters as much as 'running': a job whose background task
    dies before it flips the row to 'running' — an instance restart, or a
    DB error on the task's first query — leaves the row pending forever,
    and submit_* then rejects every retry with 409. Returns count swept.
    """
    from datetime import timedelta

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    running_cutoff = now - timedelta(minutes=settings.stuck_job_threshold_minutes)
    pending_cutoff = now - timedelta(
        minutes=settings.stuck_pending_job_threshold_minutes
    )
    swept = 0
    async with session_factory() as session:
        result = await session.execute(
            select(SignJob).where(
                or_(
                    and_(
                        SignJob.status == "running",
                        SignJob.started_at < running_cutoff,
                    ),
                    and_(
                        SignJob.status == "pending",
                        SignJob.started_at < pending_cutoff,
                    ),
                )
            )
        )
        for job in result.scalars().all():
            minutes = (
                settings.stuck_job_threshold_minutes
                if job.status == "running"
                else settings.stuck_pending_job_threshold_minutes
            )
            existing = list(job.error_details or [])
            existing.append(
                {
                    "error": (
                        f"Job marked failed by stuck-job sweeper "
                        f"({job.status} > {minutes} min)"
                    )
                }
            )
            job.error_details = existing
            job.status = "failed"
            job.completed_at = now
            swept += 1
        if swept > 0:
            await session.commit()
            log.warning("Stuck-job sweeper marked %d sign jobs as failed", swept)
    return swept
