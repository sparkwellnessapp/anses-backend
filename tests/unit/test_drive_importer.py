"""Unit tests for DriveImporter.

Uses fakes for the Drive client and GCS to keep these tests offline
and fast. The fakes mimic the surfaces the real services expose; if
the real APIs change shape, the integration tests in tests/integration/
catch it.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.models import ImportJob, PublicCertificate, Semester
from app.services.drive_importer import (
    DriveImporter,
    PDFValidationError,
    discover_pdfs,
    sweep_stuck_jobs,
    validate_pdf_bytes,
)


# ---------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------


class FakeDriveService:
    """In-memory fake of googleapiclient's Drive v3 service.

    Folder structure is given as a dict: folder_id → list of children.
    Each child has: id, name, mimeType, content (for files).
    """

    def __init__(self, folders: dict, file_contents: dict) -> None:
        self._folders = folders
        self._file_contents = file_contents

    def files(self) -> "FakeFilesResource":
        return FakeFilesResource(self)


class FakeFilesResource:
    def __init__(self, service: FakeDriveService) -> None:
        self._service = service

    def list(
        self, q: str, fields: str, pageToken: str | None = None,
        pageSize: int = 1000, supportsAllDrives: bool = True,
        includeItemsFromAllDrives: bool = True,
    ) -> "FakeListRequest":
        # q is "'folder_id' in parents and trashed=false"
        # extract folder_id
        prefix = "'"
        suffix = "' in parents"
        start = q.find(prefix) + len(prefix)
        end = q.find(suffix)
        folder_id = q[start:end]
        children = self._service._folders.get(folder_id, [])
        return FakeListRequest(children)

    def get_media(self, fileId: str, supportsAllDrives: bool = True) -> "FakeMediaRequest":
        content = self._service._file_contents.get(fileId, b"")
        return FakeMediaRequest(content)


class FakeListRequest:
    def __init__(self, children: list[dict]) -> None:
        self._children = children

    def execute(self) -> dict:
        return {"files": self._children, "nextPageToken": None}


class FakeMediaRequest:
    def __init__(self, content: bytes) -> None:
        self.content = content


# Patch MediaIoBaseDownload behavior in tests.
class _FakeMediaDownloader:
    def __init__(self, buf, request: FakeMediaRequest) -> None:
        self.buf = buf
        self.request = request
        self.done = False

    def next_chunk(self):
        if not self.done:
            self.buf.write(self.request.content)
            self.done = True
        return None, True


@pytest.fixture
def make_importer(monkeypatch, session_factory):
    """Factory fixture: creates a DriveImporter with all Drive/http layers patched.

    The new DriveImporter accepts credentials (not a built service). In tests we
    pass the FakeDriveService as credentials and monkeypatch build() to echo it
    back — so __init__'s discovery service and _download_pdf_sync's per-call
    service both resolve to the same fake.
    """
    from unittest.mock import MagicMock

    from app.services import drive_importer

    def _make(drive: FakeDriveService, gcs: FakeGCS) -> DriveImporter:
        # build() is called twice: once in __init__ (credentials=drive) and once
        # per download (http=<authorized_http>). Both should return the fake service.
        monkeypatch.setattr(drive_importer, "build", lambda *a, **kw: drive)
        monkeypatch.setattr(drive_importer.httplib2, "Http", MagicMock)
        # AuthorizedHttp wraps credentials+http; return the fake drive directly.
        monkeypatch.setattr(
            drive_importer.google_auth_httplib2,
            "AuthorizedHttp",
            lambda creds, http: drive,
        )
        monkeypatch.setattr(drive_importer, "MediaIoBaseDownload", _FakeMediaDownloader)
        return DriveImporter(
            credentials=drive,
            gcs_upload=gcs.upload,
            gcs_exists=gcs.exists,
            session_factory=session_factory,
        )

    return _make


class FakeGCS:
    """In-memory GCS substitute. Records uploads, supports exists check."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    def upload(
        self, gcs_path: str, data: bytes, content_type: str = "application/octet-stream"
    ) -> None:
        self.objects[gcs_path] = data

    def exists(self, gcs_path: str) -> bool:
        return gcs_path in self.objects


# ---------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------


_VALID_PDF = b"%PDF-1.4\n" + b"x" * 2000  # passes magic + min size
_TINY = b"%PDF-1.4"  # too small
_NOT_PDF = b"GIF89a..." + b"x" * 2000  # wrong magic


@pytest_asyncio.fixture
async def session_factory(engine):
    """Re-export the per-test engine as an async_sessionmaker.

    The conftest engine fixture creates only a subset of tables for the
    semester service tests. We need import_jobs and public_certificates
    here, so we add them.
    """
    from sqlalchemy.ext.asyncio import async_sessionmaker, AsyncSession
    from app.models import Base, ImportJob

    # Add the import_jobs table (which needs UUID + JSON fields). The
    # Python-side default for id makes this work on SQLite now.
    async with engine.begin() as conn:
        await conn.run_sync(
            lambda sync_conn: Base.metadata.create_all(
                sync_conn, tables=[ImportJob.__table__]
            )
        )

    return async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


# ---------------------------------------------------------------------
# Pure validation tests
# ---------------------------------------------------------------------


class TestValidatePDFBytes:
    def test_valid_pdf_passes(self) -> None:
        validate_pdf_bytes(_VALID_PDF)

    def test_too_small_rejected(self) -> None:
        with pytest.raises(PDFValidationError, match="too small"):
            validate_pdf_bytes(_TINY)

    def test_wrong_magic_rejected(self) -> None:
        with pytest.raises(PDFValidationError, match="magic"):
            validate_pdf_bytes(_NOT_PDF)

    def test_too_large_rejected(self, monkeypatch) -> None:
        from app.services import drive_importer

        # Shrink the max so we don't have to allocate huge buffers
        monkeypatch.setattr(
            "app.services.drive_importer.settings.pdf_max_bytes", 100
        )
        with pytest.raises(PDFValidationError, match="too large"):
            validate_pdf_bytes(_VALID_PDF)


# ---------------------------------------------------------------------
# Discovery tests
# ---------------------------------------------------------------------


class TestDiscoverPDFs:
    @pytest.mark.asyncio
    async def test_finds_pdfs_in_root(self) -> None:
        folders = {
            "root": [
                {"id": "f1", "name": "06.897.304.pdf", "mimeType": "application/pdf"},
                {"id": "f2", "name": "07.123.456.pdf", "mimeType": "application/pdf"},
            ]
        }
        drive = FakeDriveService(folders, {})

        pdfs = await discover_pdfs(drive, "root")
        assert len(pdfs) == 2
        assert {p["name"] for p in pdfs} == {"06.897.304.pdf", "07.123.456.pdf"}

    @pytest.mark.asyncio
    async def test_recursively_descends_subfolders(self) -> None:
        folders = {
            "root": [
                {"id": "sub1", "name": "DNI 06.000.000 a 06.999.999",
                 "mimeType": "application/vnd.google-apps.folder"},
                {"id": "sub2", "name": "DNI 07.000.000 a 07.999.999",
                 "mimeType": "application/vnd.google-apps.folder"},
            ],
            "sub1": [
                {"id": "f1", "name": "06.897.304.pdf", "mimeType": "application/pdf"},
            ],
            "sub2": [
                {"id": "f2", "name": "07.123.456.pdf", "mimeType": "application/pdf"},
            ],
        }
        drive = FakeDriveService(folders, {})
        pdfs = await discover_pdfs(drive, "root")
        assert len(pdfs) == 2

    @pytest.mark.asyncio
    async def test_ignores_non_pdf_files(self) -> None:
        folders = {
            "root": [
                {"id": "f1", "name": "notes.txt", "mimeType": "text/plain"},
                {"id": "f2", "name": "06.897.304.pdf", "mimeType": "application/pdf"},
            ]
        }
        drive = FakeDriveService(folders, {})
        pdfs = await discover_pdfs(drive, "root")
        assert len(pdfs) == 1
        assert pdfs[0]["name"] == "06.897.304.pdf"

    @pytest.mark.asyncio
    async def test_empty_folder_yields_empty_list(self) -> None:
        drive = FakeDriveService({"root": []}, {})
        assert await discover_pdfs(drive, "root") == []


# ---------------------------------------------------------------------
# End-to-end import tests
# ---------------------------------------------------------------------


async def _seed_semester_and_job(
    session_factory,
    *,
    semester_id: str = "2026-S1",
    folder_id: str = "root",
    mode: str = "skip_existing",
) -> tuple[Semester, ImportJob]:
    async with session_factory() as session:
        sem = Semester(
            id=semester_id,
            label="Test",
            start_date=__import__("datetime").date(2026, 1, 1),
            end_date=__import__("datetime").date(2026, 6, 30),
            status="active",
        )
        session.add(sem)
        await session.commit()

        job = ImportJob(
            semester_id=semester_id,
            drive_folder_id=folder_id,
            mode=mode,
            status="pending",
        )
        session.add(job)
        await session.commit()
        await session.refresh(job)
        return sem, job


class TestImportEndToEnd:
    @pytest.mark.asyncio
    async def test_imports_all_valid_pdfs(
        self, session_factory, make_importer
    ) -> None:
        folders = {
            "root": [
                {"id": "f1", "name": "06.897.304.pdf", "mimeType": "application/pdf"},
                {"id": "f2", "name": "07.123.456.pdf", "mimeType": "application/pdf"},
            ]
        }
        contents = {"f1": _VALID_PDF, "f2": _VALID_PDF}
        drive = FakeDriveService(folders, contents)
        gcs = FakeGCS()

        sem, job = await _seed_semester_and_job(session_factory)

        importer = make_importer(drive, gcs)
        await importer.run(job.id)

        # Verify GCS state
        assert "public/2026-S1/06897304.pdf" in gcs.objects
        assert "public/2026-S1/07123456.pdf" in gcs.objects

        # Verify DB state: job completed, certs inserted
        async with session_factory() as session:
            from sqlalchemy import select

            updated_job = await session.get(ImportJob, job.id)
            assert updated_job.status == "completed"
            assert updated_job.imported_count == 2
            assert updated_job.skipped_count == 0
            assert updated_job.error_count == 0
            assert updated_job.completed_at is not None

            certs = (
                await session.execute(
                    select(PublicCertificate).where(
                        PublicCertificate.semester_id == "2026-S1"
                    )
                )
            ).scalars().all()
            assert len(certs) == 2
            assert {c.dni for c in certs} == {"06897304", "07123456"}
            assert all(c.source == "import" for c in certs)

    @pytest.mark.asyncio
    async def test_invalid_filename_recorded_as_error(
        self, session_factory, make_importer
    ) -> None:
        folders = {
            "root": [
                {"id": "f1", "name": "README.pdf", "mimeType": "application/pdf"},
                {"id": "f2", "name": "06.897.304.pdf", "mimeType": "application/pdf"},
            ]
        }
        contents = {"f1": _VALID_PDF, "f2": _VALID_PDF}
        drive = FakeDriveService(folders, contents)
        gcs = FakeGCS()

        sem, job = await _seed_semester_and_job(session_factory)

        importer = make_importer(drive, gcs)
        await importer.run(job.id)

        async with session_factory() as session:
            updated_job = await session.get(ImportJob, job.id)
            assert updated_job.status == "completed"
            assert updated_job.imported_count == 1
            assert updated_job.error_count == 1
            assert updated_job.error_details is not None
            assert any(
                "invalid_dni" in e.get("error", "")
                for e in updated_job.error_details
            )

    @pytest.mark.asyncio
    async def test_invalid_pdf_bytes_recorded_as_error(
        self, session_factory, make_importer
    ) -> None:
        folders = {
            "root": [
                {"id": "f1", "name": "06.897.304.pdf", "mimeType": "application/pdf"},
            ]
        }
        contents = {"f1": _NOT_PDF}
        drive = FakeDriveService(folders, contents)
        gcs = FakeGCS()

        sem, job = await _seed_semester_and_job(session_factory)
        importer = make_importer(drive, gcs)
        await importer.run(job.id)

        async with session_factory() as session:
            updated_job = await session.get(ImportJob, job.id)
            assert updated_job.error_count == 1
            assert updated_job.imported_count == 0
            assert "public/2026-S1/06897304.pdf" not in gcs.objects

    @pytest.mark.asyncio
    async def test_skip_existing_skips_when_both_gcs_and_db_have_row(
        self, session_factory, make_importer
    ) -> None:
        folders = {
            "root": [
                {"id": "f1", "name": "06.897.304.pdf", "mimeType": "application/pdf"},
            ]
        }
        contents = {"f1": _VALID_PDF}
        drive = FakeDriveService(folders, contents)
        gcs = FakeGCS()

        sem, job = await _seed_semester_and_job(session_factory, mode="skip_existing")

        # Pre-populate as if a previous run had imported it
        gcs.objects["public/2026-S1/06897304.pdf"] = _VALID_PDF
        async with session_factory() as session:
            cert = PublicCertificate(
                semester_id="2026-S1",
                dni="06897304",
                gcs_path="public/2026-S1/06897304.pdf",
                source="import",
                file_size=len(_VALID_PDF),
            )
            session.add(cert)
            await session.commit()

        importer = make_importer(drive, gcs)
        await importer.run(job.id)

        async with session_factory() as session:
            updated_job = await session.get(ImportJob, job.id)
            assert updated_job.skipped_count == 1
            assert updated_job.imported_count == 0


# ---------------------------------------------------------------------
# Stuck-job sweeper tests
# ---------------------------------------------------------------------


class TestStuckJobSweeper:
    @pytest.mark.asyncio
    async def test_sweeps_old_running_job(self, session_factory) -> None:
        from datetime import datetime, timedelta, timezone

        # Seed a semester (FK target)
        async with session_factory() as session:
            sem = Semester(
                id="2026-S1",
                label="X",
                start_date=__import__("datetime").date(2026, 1, 1),
                end_date=__import__("datetime").date(2026, 6, 30),
                status="active",
            )
            session.add(sem)
            await session.commit()

            old_job = ImportJob(
                semester_id="2026-S1",
                drive_folder_id="root",
                status="running",
                started_at=datetime.now(timezone.utc) - timedelta(hours=5),
            )
            session.add(old_job)
            await session.commit()
            old_id = old_job.id

        swept = await sweep_stuck_jobs(session_factory)
        assert swept == 1

        async with session_factory() as session:
            job = await session.get(ImportJob, old_id)
            assert job.status == "failed"
            assert job.completed_at is not None

    @pytest.mark.asyncio
    async def test_does_not_sweep_recent_running_job(self, session_factory) -> None:
        async with session_factory() as session:
            sem = Semester(
                id="2026-S1",
                label="X",
                start_date=__import__("datetime").date(2026, 1, 1),
                end_date=__import__("datetime").date(2026, 6, 30),
                status="active",
            )
            session.add(sem)
            await session.commit()

            recent_job = ImportJob(
                semester_id="2026-S1",
                drive_folder_id="root",
                status="running",
            )
            session.add(recent_job)
            await session.commit()
            recent_id = recent_job.id

        swept = await sweep_stuck_jobs(session_factory)
        assert swept == 0

        async with session_factory() as session:
            job = await session.get(ImportJob, recent_id)
            assert job.status == "running"

    @pytest.mark.asyncio
    async def test_empty_when_no_running_jobs(self, session_factory) -> None:
        swept = await sweep_stuck_jobs(session_factory)
        assert swept == 0

    @pytest.mark.asyncio
    async def test_sweeps_orphaned_pending_job(self, session_factory) -> None:
        """A job whose task died before flipping it to 'running'.

        This is the state that used to wedge a semester permanently: the
        submit endpoint rejects new jobs while one is pending, and the
        sweeper only ever looked at 'running'.
        """
        from datetime import datetime, timedelta, timezone

        async with session_factory() as session:
            sem = Semester(
                id="2026-S1",
                label="X",
                start_date=__import__("datetime").date(2026, 1, 1),
                end_date=__import__("datetime").date(2026, 6, 30),
                status="active",
            )
            session.add(sem)
            await session.commit()

            orphan = ImportJob(
                semester_id="2026-S1",
                drive_folder_id="root",
                status="pending",
                started_at=datetime.now(timezone.utc) - timedelta(minutes=30),
            )
            session.add(orphan)
            await session.commit()
            orphan_id = orphan.id

        swept = await sweep_stuck_jobs(session_factory)
        assert swept == 1

        async with session_factory() as session:
            job = await session.get(ImportJob, orphan_id)
            assert job.status == "failed"
            assert job.completed_at is not None
            assert "pending" in job.error_details[-1]["error"]

    @pytest.mark.asyncio
    async def test_does_not_sweep_freshly_pending_job(self, session_factory) -> None:
        """A job submitted seconds ago is still on its way to 'running'."""
        async with session_factory() as session:
            sem = Semester(
                id="2026-S1",
                label="X",
                start_date=__import__("datetime").date(2026, 1, 1),
                end_date=__import__("datetime").date(2026, 6, 30),
                status="active",
            )
            session.add(sem)
            await session.commit()

            fresh = ImportJob(
                semester_id="2026-S1",
                drive_folder_id="root",
                status="pending",
            )
            session.add(fresh)
            await session.commit()
            fresh_id = fresh.id

        swept = await sweep_stuck_jobs(session_factory)
        assert swept == 0

        async with session_factory() as session:
            job = await session.get(ImportJob, fresh_id)
            assert job.status == "pending"
