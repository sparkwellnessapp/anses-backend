"""Sign job orchestrator.

Manages the full lifecycle of a sign-and-upload job:
  preview  → sync check: validates Drive folder, detects collisions, returns
             a preview card for the admin to review (no DB writes)
  submit   → creates a sign_jobs row, fires the background runner
  run      → background coroutine: sign + GCS + DB + Drive, per cert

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

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import settings
from app.models import PublicCertificate, SignJob, Signature
from app.schemas.sign_job import RotationEntry, SignJobPreviewResponse
from app.services import drive_uploader, gcs_client, pdf_signer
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
        mode: str,
    ) -> SignJobPreviewResponse:
        """Compute a preview summary without any side effects."""
        # Parse valid DNIs from filenames.
        dni_to_filename: dict[str, str] = {}
        for filename, _ in pdf_files:
            try:
                dni = normalize_dni_from_filename(filename)
                dni_to_filename[dni] = filename
            except InvalidDNIError:
                pass  # excluded from file_count

        file_count = len(dni_to_filename)

        # Validate Drive folder.
        folder_valid, folder_writable, folder_name = await asyncio.to_thread(
            drive_uploader.validate_folder, self._credentials, drive_folder_id
        )

        # Detect collisions: DNIs that already have any cert for this semester.
        collision_filenames: list[str] = []
        if dni_to_filename:
            async with self._session_factory() as session:
                stmt = select(PublicCertificate.dni).where(
                    PublicCertificate.semester_id == semester_id,
                    PublicCertificate.dni.in_(list(dni_to_filename.keys())),
                )
                result = await session.execute(stmt)
                colliding_dnies = {row[0] for row in result.all()}

            for dni, filename in dni_to_filename.items():
                if dni in colliding_dnies:
                    collision_filenames.append(filename)

        collision_count = len(collision_filenames)
        collisions = sorted(collision_filenames)[:50]

        # Compute expected rotation breakdown.
        to_sign = max(
            file_count - (collision_count if mode == "skip_existing" else 0), 0
        )
        rotation_breakdown = await self._rotation_breakdown(
            signature_ids=signature_ids, cert_count=to_sign
        )

        return SignJobPreviewResponse(
            file_count=file_count,
            rotation_breakdown=rotation_breakdown,
            drive_folder_name=folder_name,
            drive_folder_valid=folder_valid,
            drive_folder_writable=folder_writable,
            collision_count=collision_count,
            collisions=collisions,
            mode_action_summary=_mode_summary(mode, collision_count),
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
        mode: str,
    ) -> SignJob:
        """Create a sign_jobs row and fire the background runner."""
        # Rotation order is fixed at submission time and stored in the DB.
        rotation = random.sample(signature_ids, k=len(signature_ids))

        async with self._session_factory() as session:
            job = SignJob(
                semester_id=semester_id,
                drive_folder_id=drive_folder_id,
                signature_ids=rotation,
                mode=mode,
                status="pending",
                total_files=len(pdf_files),
            )
            session.add(job)
            await session.commit()
            await session.refresh(job)
            job_id = job.id

        asyncio.create_task(self._run_background(job_id, pdf_files))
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
                "Starting sign job %s (semester=%s folder=%s mode=%s files=%d)",
                job_id,
                job.semester_id,
                job.drive_folder_id,
                job.mode,
                len(pdf_files),
            )

            seal_png = await asyncio.to_thread(
                gcs_client.download_bytes, settings.seal_gcs_path
            )
            sig_pngs = await self._load_signature_pngs(job.signature_ids)

            # Discover sub-folders and build DNI-range routing map.
            subfolders = await asyncio.to_thread(
                drive_uploader.list_subfolders,
                self._credentials,
                job.drive_folder_id,
            )
            range_map = drive_uploader.build_subfolder_range_map(subfolders)
            log.info(
                "Sign job %s: found %d sub-folder range(s) in parent folder",
                job_id,
                len(range_map),
            )

            # Snapshot existing PDFs per target folder for collision detection.
            # Keys: folder_id → {filename: drive_file_id}.
            # Always include the parent as the fallback destination.
            target_folder_ids = {job.drive_folder_id} | {fid for _, _, fid in range_map}
            per_folder_index: dict[str, dict[str, str]] = {}
            for fid in target_folder_ids:
                snapshot = await asyncio.to_thread(
                    drive_uploader.list_files_in_folder, self._credentials, fid
                )
                per_folder_index[fid] = {f["name"]: f["id"] for f in snapshot}

            signed = skipped = errored = 0
            errors: list[dict] = []
            sig_idx = 0
            last_flush_t = time.monotonic()
            unflushed = 0

            for filename, pdf_bytes in pdf_files:
                outcome = "error"  # will be overwritten on success/skip
                error_entry: dict | None = None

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

                    existing = await self._get_cert(job.semester_id, dni)

                    if existing is not None and job.mode == "skip_existing":
                        skipped += 1
                        unflushed += 1
                        last_flush_t, unflushed = await _maybe_flush(
                            self, job_id, signed, skipped, errored, errors,
                            last_flush_t, unflushed,
                        )
                        continue

                    # Assign next signature (advances even on subsequent error).
                    sig_uuid = job.signature_ids[sig_idx % len(job.signature_ids)]
                    sig_idx += 1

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

                    gcs_path = f"public/{job.semester_id}/{dni}.pdf"
                    await asyncio.to_thread(
                        gcs_client.upload_bytes, gcs_path, signed_pdf, "application/pdf"
                    )
                    await self._upsert_cert(
                        semester_id=job.semester_id,
                        dni=dni,
                        gcs_path=gcs_path,
                        file_size=len(signed_pdf),
                        existing=existing,
                    )

                    # Route to the correct sub-folder by DNI range; fall back
                    # to the parent folder if the DNI is outside all ranges.
                    target_folder_id = drive_uploader.route_to_subfolder(
                        range_map, dni, job.drive_folder_id
                    )
                    folder_index = per_folder_index.setdefault(target_folder_id, {})

                    # Drive upload — preserve the original filename (e.g. "07.915.255.pdf").
                    drive_filename = filename if filename.lower().endswith(".pdf") else f"{filename}.pdf"
                    if job.mode == "append":
                        upload_name = drive_uploader._next_append_name(
                            set(folder_index.keys()), drive_filename
                        )
                        existing_drive_id = None
                    elif job.mode == "override":
                        upload_name = drive_filename
                        existing_drive_id = folder_index.get(drive_filename)
                    else:
                        upload_name = drive_filename
                        existing_drive_id = None

                    try:
                        new_drive_id = await asyncio.to_thread(
                            drive_uploader.upload_pdf,
                            self._credentials,
                            folder_id=target_folder_id,
                            filename=upload_name,
                            pdf_bytes=signed_pdf,
                            existing_file_id=existing_drive_id,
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
                "Sign job %s done: signed=%d skipped=%d errors=%d",
                job_id,
                signed,
                skipped,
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

    async def _get_cert(
        self, semester_id: str, dni: str
    ) -> PublicCertificate | None:
        async with self._session_factory() as session:
            result = await session.execute(
                select(PublicCertificate).where(
                    PublicCertificate.semester_id == semester_id,
                    PublicCertificate.dni == dni,
                )
            )
            return result.scalar_one_or_none()

    async def _upsert_cert(
        self,
        *,
        semester_id: str,
        dni: str,
        gcs_path: str,
        file_size: int,
        existing: PublicCertificate | None,
    ) -> None:
        async with self._session_factory() as session:
            if existing is not None:
                cert = await session.get(PublicCertificate, existing.id)
                if cert is not None:
                    cert.source = "signed"
                    cert.gcs_path = gcs_path
                    cert.file_size = file_size
                    await session.commit()
                    return
            session.add(
                PublicCertificate(
                    semester_id=semester_id,
                    dni=dni,
                    gcs_path=gcs_path,
                    source="signed",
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
    """Mark stale 'running' sign jobs as failed. Returns count swept."""
    from datetime import timedelta

    threshold = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(
        minutes=settings.stuck_job_threshold_minutes
    )
    swept = 0
    async with session_factory() as session:
        result = await session.execute(
            select(SignJob).where(
                SignJob.status == "running",
                SignJob.started_at < threshold,
            )
        )
        for job in result.scalars().all():
            job.status = "failed"
            job.completed_at = datetime.now(timezone.utc).replace(tzinfo=None)
            existing = list(job.error_details or [])
            existing.append(
                {
                    "error": (
                        f"Job marked failed by stuck-job sweeper "
                        f"(running > {settings.stuck_job_threshold_minutes} min)"
                    )
                }
            )
            job.error_details = existing
            swept += 1
        if swept > 0:
            await session.commit()
            log.warning("Stuck-job sweeper marked %d sign jobs as failed", swept)
    return swept


def _mode_summary(mode: str, collision_count: int) -> str:
    if mode == "skip_existing":
        return f"{collision_count} cert(s) ya existen y serán omitidos."
    if mode == "override":
        return f"{collision_count} cert(s) ya existen y serán reemplazados (GCS + DB + Drive)."
    if mode == "append":
        return (
            f"{collision_count} cert(s) ya existen; "
            "se añadirá una copia firmada con sufijo numérico en Drive."
        )
    return ""
