"""Path A: Caja sign and download locally.

Uses sign_jobs table (job_type='caja_local_sign') so progress and results
survive Cloud Run instance recycling and multi-instance routing. The ZIP is
stored in GCS under temp/ with a short-lived signed URL returned in
sign_jobs.output_zip_url on completion.

Polling reuses the existing GET /api/admin/sign-jobs/{job_id} endpoint.
When status='completed', output_zip_url contains the download link.
"""

import asyncio
import io
import logging
import random
import uuid
import zipfile
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import settings
from app.models import SignJob, Signature
from app.services import background, drive_uploader, gcs_client, pdf_signer
from app.services.dni import InvalidDNIError, normalize_caja_dni_from_filename

log = logging.getLogger(__name__)

_ZIP_TTL_MINUTES = 60       # signed URL lifetime for the ZIP download
_JOB_RETENTION_HOURS = 24  # GCS temp objects + DB rows older than this are cleaned up


class LocalSignService:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        credentials: Any,
    ) -> None:
        self._session_factory = session_factory
        self._credentials = credentials

    async def preview(
        self,
        pdf_files: list[tuple[str, bytes]],
        signature_ids: list[str],
    ) -> dict:
        """Preview: file count + rotation breakdown with signature names."""
        valid_count = sum(1 for filename, _ in pdf_files if self._is_valid(filename))
        s = len(signature_ids)
        if s == 0 or valid_count == 0:
            return {"file_count": valid_count, "rotation_breakdown": []}

        name_by_id = await self._load_sig_names(signature_ids)
        base, extra = divmod(valid_count, s)
        rotation = [
            {
                "signature_id": sid,
                "signature_name": name_by_id.get(sid, sid),
                "count": base + (1 if i < extra else 0),
            }
            for i, sid in enumerate(signature_ids)
        ]
        return {"file_count": valid_count, "rotation_breakdown": rotation}

    async def _load_sig_names(self, signature_ids: list[str]) -> dict[str, str]:
        async with self._session_factory() as session:
            stmt = select(Signature).where(
                Signature.id.in_([uuid.UUID(sid) for sid in signature_ids])
            )
            sigs = (await session.execute(stmt)).scalars().all()
        return {str(sig.id): sig.name for sig in sigs}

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
        pdf_files: list[tuple[str, bytes]],
        signature_ids: list[str],
    ) -> SignJob:
        rotation = random.sample(signature_ids, k=len(signature_ids))
        async with self._session_factory() as session:
            job = SignJob(
                semester_id=semester_id,
                drive_folder_id="",          # unused for this job type
                signature_ids=rotation,
                job_type="caja_local_sign",
                status="pending",
                total_files=len(pdf_files),
            )
            session.add(job)
            await session.commit()
            await session.refresh(job)
            job_id = job.id

        background.spawn(
            self._run(job_id, pdf_files, rotation), name=f"local-sign-{job_id}"
        )
        return job

    async def _run(
        self,
        job_id: uuid.UUID,
        pdf_files: list[tuple[str, bytes]],
        rotation: list[str],
    ) -> None:
        try:
            async with self._session_factory() as session:
                job = await session.get(SignJob, job_id)
                if not job:
                    return
                job.status = "running"
                await session.commit()

            seal_png = await asyncio.to_thread(gcs_client.download_bytes, settings.seal_gcs_path)
            sig_pngs = await self._load_sig_pngs(rotation)

            signed_files: list[tuple[str, bytes]] = []
            sig_idx = 0
            used_names: set[str] = set()
            signed = errored = 0
            errors: list[dict] = []

            for filename, pdf_bytes in pdf_files:
                try:
                    dni = normalize_caja_dni_from_filename(filename)
                except InvalidDNIError as exc:
                    errored += 1
                    errors.append({"filename": filename, "error": f"invalid_dni: {exc}"})
                    continue

                sig_uuid = rotation[sig_idx % len(rotation)]
                sig_png = sig_pngs.get(sig_uuid)
                if sig_png is None:
                    errored += 1
                    errors.append({"filename": filename, "error": "signature_not_found"})
                    continue

                try:
                    signed_pdf = await asyncio.to_thread(
                        pdf_signer.stamp_pdf, pdf_bytes,
                        signature_png=sig_png, seal_png=seal_png,
                        document_type="caja",
                    )
                except Exception as exc:
                    errored += 1
                    errors.append({"filename": filename, "error": f"sign_error: {exc}"})
                    continue

                # Rotation index advances only after a successful sign.
                sig_idx += 1

                zip_name = drive_uploader._next_append_name(used_names, f"{dni}-caja.pdf")
                used_names.add(zip_name)
                signed_files.append((zip_name, signed_pdf))
                signed += 1

            # Build ZIP and upload to GCS temp path.
            zip_buffer = io.BytesIO()
            with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zf:
                for name, data in signed_files:
                    zf.writestr(name, data)
            zip_bytes = zip_buffer.getvalue()

            timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            gcs_temp_path = f"temp/caja-sign/{job_id}/caja-firmados-{timestamp}.zip"
            await asyncio.to_thread(
                gcs_client.upload_bytes, gcs_temp_path, zip_bytes, "application/zip"
            )
            zip_url = await asyncio.to_thread(
                gcs_client.generate_signed_url, gcs_temp_path, _ZIP_TTL_MINUTES
            )

            async with self._session_factory() as session:
                job_row = await session.get(SignJob, job_id)
                if job_row:
                    job_row.signed_count = signed
                    job_row.error_count = errored
                    if errors:
                        job_row.error_details = errors
                    job_row.output_zip_url = zip_url
                    job_row.status = "completed"
                    job_row.completed_at = datetime.now(timezone.utc).replace(tzinfo=None)
                    await session.commit()

        except Exception:
            log.exception("LocalSignJob %s failed catastrophically", job_id)
            async with self._session_factory() as session:
                job_row = await session.get(SignJob, job_id)
                if job_row:
                    job_row.status = "failed"
                    job_row.completed_at = datetime.now(timezone.utc).replace(tzinfo=None)
                    await session.commit()

    async def _load_sig_pngs(self, signature_ids: list[str]) -> dict[str, bytes]:
        async with self._session_factory() as session:
            stmt = select(Signature).where(
                Signature.id.in_([uuid.UUID(sid) for sid in signature_ids])
            )
            sigs = (await session.execute(stmt)).scalars().all()
        pngs: dict[str, bytes] = {}
        for sig in sigs:
            data = await asyncio.to_thread(gcs_client.download_bytes, sig.gcs_path)
            pngs[str(sig.id)] = data
        return pngs


async def cleanup_expired_local_sign_jobs(
    session_factory: async_sessionmaker[AsyncSession],
) -> int:
    """Delete completed caja_local_sign rows older than _JOB_RETENTION_HOURS.

    Called on app startup. Also deletes the corresponding GCS temp objects.
    Returns count of rows deleted.
    """
    threshold = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(
        hours=_JOB_RETENTION_HOURS
    )
    deleted = 0
    async with session_factory() as session:
        result = await session.execute(
            select(SignJob).where(
                SignJob.job_type == "caja_local_sign",
                SignJob.completed_at < threshold,
            )
        )
        for job in result.scalars().all():
            gcs_prefix = f"temp/caja-sign/{job.id}/"
            try:
                await asyncio.to_thread(gcs_client.delete_prefix, gcs_prefix)
            except Exception:
                log.warning("cleanup: failed to delete GCS objects at %s", gcs_prefix)
            await session.delete(job)
            deleted += 1
        if deleted > 0:
            await session.commit()
            log.info("cleanup: deleted %d expired caja_local_sign jobs", deleted)
    return deleted
