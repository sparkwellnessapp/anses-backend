"""Path B: upload pre-signed Caja PDFs to GCS + Drive + DB, no signing.

Step ordering invariant (same as Path C):
  GCS upload → Drive upload → DB insert.
A row in public_certificates implies all three destinations succeeded.
"""

import asyncio
import logging
import time
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import settings
from app.models import PublicCertificate, SignJob
from app.services import background, drive_uploader, gcs_client
from app.services.dni import InvalidDNIError, normalize_caja_dni_from_filename

log = logging.getLogger(__name__)


class PublishJobService:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        credentials: Any,
    ) -> None:
        self._session_factory = session_factory
        self._credentials = credentials

    async def preview(
        self, *, drive_folder_id: str, pdf_files: list[tuple[str, bytes]]
    ) -> dict:
        valid_count = sum(1 for f, _ in pdf_files if self._is_valid(f))
        folder_valid, folder_writable, folder_name = await asyncio.to_thread(
            drive_uploader.validate_folder, self._credentials, drive_folder_id
        )
        return {
            "file_count": valid_count,
            "drive_folder_name": folder_name,
            "drive_folder_valid": folder_valid,
            "drive_folder_writable": folder_writable,
        }

    def _is_valid(self, filename: str) -> bool:
        try:
            normalize_caja_dni_from_filename(filename)
            return True
        except InvalidDNIError:
            return False

    async def submit(
        self,
        *,
        semester_id: str,
        drive_folder_id: str,
        pdf_files: list[tuple[str, bytes]],
    ) -> SignJob:
        async with self._session_factory() as session:
            job = SignJob(
                semester_id=semester_id,
                drive_folder_id=drive_folder_id,
                signature_ids=None,        # no signing for this path
                job_type="caja_publish",
                status="pending",
                total_files=len(pdf_files),
            )
            session.add(job)
            await session.commit()
            await session.refresh(job)
            job_id = job.id

        background.spawn(self._run(job_id, pdf_files), name=f"publish-{job_id}")
        return job

    async def _run(
        self, job_id: uuid.UUID, pdf_files: list[tuple[str, bytes]]
    ) -> None:
        try:
            async with self._session_factory() as session:
                job = await session.get(SignJob, job_id)
                if not job:
                    return
                job.status = "running"
                await session.commit()
                await session.refresh(job)

            folder_snapshot = await asyncio.to_thread(
                drive_uploader.list_files_in_folder, self._credentials, job.drive_folder_id
            )
            folder_index: dict[str, str] = {f["name"]: f["id"] for f in folder_snapshot}

            published = errored = 0
            errors: list[dict] = []
            last_flush = time.monotonic()
            unflushed = 0

            for filename, pdf_bytes in pdf_files:
                try:
                    try:
                        dni = normalize_caja_dni_from_filename(filename)
                    except InvalidDNIError as exc:
                        errors.append({"filename": filename, "error": f"invalid_dni: {exc}"})
                        errored += 1
                        unflushed += 1
                        continue

                    if pdf_bytes[:4] != b"%PDF":
                        errors.append({"filename": filename, "error": "not_a_pdf"})
                        errored += 1
                        unflushed += 1
                        continue

                    drive_filename = f"{dni}-caja.pdf"
                    upload_name = drive_uploader._next_append_name(
                        set(folder_index.keys()), drive_filename
                    )
                    gcs_path = f"public/{job.semester_id}/{upload_name}"

                    # Step 1: GCS
                    await asyncio.to_thread(
                        gcs_client.upload_bytes, gcs_path, pdf_bytes, "application/pdf"
                    )

                    # Step 2: Drive (with retry)
                    try:
                        new_drive_id = await asyncio.to_thread(
                            drive_uploader.upload_pdf,
                            self._credentials,
                            folder_id=job.drive_folder_id,
                            filename=upload_name,
                            pdf_bytes=pdf_bytes,
                        )
                    except drive_uploader.DriveUploadError as exc:
                        errors.append({"filename": filename, "error": f"drive_error: {exc}"})
                        errored += 1
                        unflushed += 1
                        continue

                    folder_index[upload_name] = new_drive_id

                    # Step 3: DB — only after GCS and Drive have succeeded
                    async with self._session_factory() as session:
                        session.add(PublicCertificate(
                            semester_id=job.semester_id,
                            dni=dni,
                            gcs_path=gcs_path,
                            source="caja_unsigned",
                            document_type="caja",
                            is_visible=True,
                            file_size=len(pdf_bytes),
                        ))
                        await session.commit()

                    published += 1
                    unflushed += 1

                except Exception as exc:
                    log.exception("PublishJob %s: unexpected error on %s", job_id, filename)
                    errors.append({"filename": filename, "error": f"unexpected: {exc}"})
                    errored += 1
                    unflushed += 1

                if (
                    unflushed >= settings.import_progress_flush_every_files
                    or time.monotonic() - last_flush >= settings.import_progress_flush_every_seconds
                ):
                    await self._flush(job_id, published, errored, errors)
                    last_flush = time.monotonic()
                    unflushed = 0

            await self._flush(job_id, published, errored, errors)
            async with self._session_factory() as session:
                job_row = await session.get(SignJob, job_id)
                if job_row:
                    job_row.status = "completed"
                    job_row.completed_at = datetime.now(timezone.utc).replace(tzinfo=None)
                    await session.commit()

        except Exception:
            log.exception("PublishJob %s failed catastrophically", job_id)
            async with self._session_factory() as session:
                job_row = await session.get(SignJob, job_id)
                if job_row:
                    job_row.status = "failed"
                    job_row.completed_at = datetime.now(timezone.utc).replace(tzinfo=None)
                    await session.commit()

    async def _flush(self, job_id, published, errored, errors):
        async with self._session_factory() as session:
            job = await session.get(SignJob, job_id)
            if job:
                job.signed_count = published   # reusing signed_count as published_count
                job.error_count = errored
                if errors:
                    job.error_details = list(errors)
                await session.commit()
