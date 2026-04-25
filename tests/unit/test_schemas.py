"""Tests for Pydantic schema validation rules.

These tests exercise the Pydantic validators directly; no DB, no I/O.
They catch validation regressions cheaply and document the contracts
the API accepts.
"""

from datetime import date

import pytest
from pydantic import ValidationError as PydanticValidationError

from app.schemas.semester import SemesterCreate
from app.schemas.certificate import (
    CertificateBulkVisibilityRequest,
    CertificateBulkDeleteRequest,
)


class TestSemesterCreate:
    def test_valid(self) -> None:
        sem = SemesterCreate(
            id="2026-S1",
            label="I Semestre 2026",
            start_date=date(2026, 1, 1),
            end_date=date(2026, 6, 30),
        )
        assert sem.id == "2026-S1"
        assert sem.drive_folder_id is None

    @pytest.mark.parametrize(
        "bad_id",
        [
            "2026-Q1",        # quarterly, not currently allowed
            "2026-S3",        # semester 3 doesn't exist
            "2026-s1",        # lowercase s
            "2026S1",         # missing hyphen
            "26-S1",          # 2-digit year
            "2026-S1-extra",  # garbage suffix
            "",
        ],
    )
    def test_invalid_id_format_rejected(self, bad_id: str) -> None:
        with pytest.raises(PydanticValidationError):
            SemesterCreate(
                id=bad_id,
                label="X",
                start_date=date(2026, 1, 1),
                end_date=date(2026, 6, 30),
            )

    def test_end_before_start_rejected(self) -> None:
        with pytest.raises(PydanticValidationError):
            SemesterCreate(
                id="2026-S1",
                label="X",
                start_date=date(2026, 6, 30),
                end_date=date(2026, 1, 1),
            )

    def test_equal_dates_rejected(self) -> None:
        with pytest.raises(PydanticValidationError):
            SemesterCreate(
                id="2026-S1",
                label="X",
                start_date=date(2026, 1, 1),
                end_date=date(2026, 1, 1),
            )


class TestBulkVisibilitySchema:
    def test_empty_ids_rejected(self) -> None:
        with pytest.raises(PydanticValidationError):
            CertificateBulkVisibilityRequest(ids=[], is_visible=True)

    def test_oversize_batch_rejected(self) -> None:
        import uuid

        ids = [uuid.uuid4() for _ in range(501)]
        with pytest.raises(PydanticValidationError):
            CertificateBulkVisibilityRequest(ids=ids, is_visible=False)


class TestBulkDeleteSchema:
    def test_empty_ids_rejected(self) -> None:
        with pytest.raises(PydanticValidationError):
            CertificateBulkDeleteRequest(ids=[])
