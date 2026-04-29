"""Semester lifecycle state machine.

Semesters transition through: active → inactive → deleted.

Transitions are triggered lazily — by admin creating a new semester
(the `create_with_lifecycle` entry point), or explicitly
(the `delete` entry point).

This module owns the lifecycle invariants. No other code should update
a semester's `status` field directly; that way this service is the
single place where transitions can be reasoned about.
"""

import logging
import uuid
from datetime import date
from typing import Protocol

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Semester

log = logging.getLogger(__name__)


class GCSPrefixDeleter(Protocol):
    """Protocol for the GCS deletion capability the service needs.

    Abstracting this as a Protocol lets tests inject a fake without
    standing up real GCS, and lets the service stay ignorant of how
    deletion is implemented (it just knows: "call this, give me a count
    or let me handle the failure").
    """

    def __call__(self, prefix: str) -> int: ...


def _gcs_prefix_for_semester(semester_id: str) -> str:
    """The GCS path prefix owning all certificates for a semester.

    Extracted as a module-level function so the convention is defined
    in exactly one place. If we ever change the layout, this is the
    single point of update.
    """
    return f"public/{semester_id}/"


class SemesterService:
    """Manages semester lifecycle transitions.

    Instantiated per-request with an async SQLAlchemy session and a GCS
    prefix deleter (defaults to the real GCS client). The deleter is
    injectable so unit tests can substitute a fake.
    """

    def __init__(
        self,
        session: AsyncSession,
        gcs_prefix_deleter: GCSPrefixDeleter | None = None,
    ) -> None:
        self.session = session
        if gcs_prefix_deleter is None:
            # Import here to avoid forcing GCS dependencies on unit tests
            # that construct the service with a fake deleter.
            from app.services.gcs_client import delete_prefix

            gcs_prefix_deleter = delete_prefix
        self._delete_gcs_prefix = gcs_prefix_deleter

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def create_with_lifecycle(
        self,
        *,
        id: str,
        label: str,
        start_date: date,
        end_date: date,
        drive_folder_id: str | None = None,
        actor: str = "lifecycle",
        request_id: str | None = None,
    ) -> Semester:
        """Create a new semester and advance the lifecycle state machine.

        In one transaction:
          1. Insert the new semester with status='active'.
          2. Demote the previous active semester (by date) to 'inactive'.

        Then, outside the transaction, best-effort:
          3. Hard-delete the semester two cycles back (status='inactive',
             whose end_date is older than the one demoted in step 2).
             Removes its GCS objects and marks its row status='deleted'.

        The atomicity boundary is deliberate (Q1, (b)): the critical
        invariant is "new is live, previous is hidden". Hard-delete is
        cleanup — if it partially fails, we log and move on. Orphans
        don't break correctness.

        Raises:
            ValueError: if end_date <= start_date, or if a semester
                with this id already exists.
        """
        if end_date <= start_date:
            raise ValueError(
                f"end_date {end_date} must be after start_date {start_date}"
            )

        existing = await self.session.get(Semester, id)
        if existing is not None:
            raise ValueError(f"Semester {id!r} already exists")

        _request_id = request_id or str(uuid.uuid4())

        new_semester = Semester(
            id=id,
            label=label,
            start_date=start_date,
            end_date=end_date,
            drive_folder_id=drive_folder_id,
            status="active",
            is_visible=True,
        )
        self.session.add(new_semester)

        demoted = await self._demote_previous_active(
            before_date=start_date,
            new_semester_id=id,
        )
        if demoted is not None:
            log.info(
                "Demoted previous active semester %s to inactive (triggered by new semester %s)",
                demoted.id,
                id,
            )
            # Cascade is_visible=False to all certs in the demoted semester,
            # in the same transaction as the demotion itself.
            from app.services.visibility import apply_semester_visibility_change

            await apply_semester_visibility_change(
                self.session,
                demoted,
                False,
                actor=actor,
                request_id=_request_id,
                source="lifecycle",
            )

        # Commit the creation + demotion + cascade atomically.
        try:
            await self.session.commit()
        except Exception:
            await self.session.rollback()
            raise

        # Best-effort age-out: find and hard-delete the pre-previous semester.
        # Runs in its own transaction inside `delete()`. Failures are logged
        # and swallowed per the Q1(b) contract.
        if demoted is not None:
            try:
                await self._hard_delete_older_inactive(
                    before_date=demoted.end_date
                )
            except Exception:
                log.exception(
                    "Age-out hard-delete after creating %s failed; "
                    "older semester remains inactive. Admin can retry.",
                    id,
                )

        return new_semester

    async def delete(self, semester_id: str) -> None:
        """Admin-initiated hard delete of a semester.

        Marks the semester's row as status='deleted' (audit trail),
        deletes all public_certificates for it, then deletes all its
        GCS objects.

        Unconditional. The admin has explicitly chosen this. UI-level
        guardrails (confirmation dialogs) belong in the frontend.

        Raises:
            ValueError: if no semester with this id exists.
        """
        semester = await self.session.get(Semester, semester_id)
        if semester is None:
            raise ValueError(f"Semester {semester_id!r} does not exist")

        # Explicit delete of dependent certificates. We do not delete the
        # semester row itself (PRD: keep as audit trail, status='deleted').
        from app.models import PublicCertificate

        await self.session.execute(
            PublicCertificate.__table__.delete().where(
                PublicCertificate.semester_id == semester_id
            )
        )
        semester.status = "deleted"

        try:
            await self.session.commit()
        except Exception:
            await self.session.rollback()
            raise

        # GCS cleanup outside the transaction — best-effort.
        try:
            count = self._delete_gcs_prefix(_gcs_prefix_for_semester(semester_id))
            log.info("Deleted %d GCS objects for semester %s", count, semester_id)
        except Exception:
            log.exception(
                "Failed to delete GCS objects for semester %s; orphans left for reconciler",
                semester_id,
            )

    # ------------------------------------------------------------------
    # Internal helpers — lifecycle transitions
    # ------------------------------------------------------------------

    async def _demote_previous_active(
        self,
        *,
        before_date: date,
        new_semester_id: str,
    ) -> Semester | None:
        """Find the currently-active semester whose end_date is before
        the given date and flip it to inactive.

        Date-based lookup rather than "most recently created" — robust
        to out-of-order imports (e.g., retroactively importing an old
        semester).

        Returns the demoted semester, or None if there was no prior
        active semester to demote (bootstrap case).
        """
        stmt = (
            select(Semester)
            .where(Semester.status == "active")
            .where(Semester.end_date < before_date)
            .where(Semester.id != new_semester_id)
            .order_by(Semester.end_date.desc())
            .limit(1)
        )
        result = await self.session.execute(stmt)
        previous = result.scalar_one_or_none()
        if previous is None:
            return None

        previous.status = "inactive"
        return previous

    async def _hard_delete_older_inactive(self, *, before_date: date) -> None:
        """Hard-delete the most recent 'inactive' semester whose end_date
        is older than the given date.

        Called after demotion: if semester A was just demoted because
        end_date < new_start, then the one we want to age out is the
        already-inactive semester whose end_date < A.end_date.

        Errors propagate. The caller (create_with_lifecycle) decides
        whether to swallow them per the best-effort lifecycle contract.
        """
        stmt = (
            select(Semester)
            .where(Semester.status == "inactive")
            .where(Semester.end_date < before_date)
            .order_by(Semester.end_date.desc())
            .limit(1)
        )
        result = await self.session.execute(stmt)
        victim = result.scalar_one_or_none()
        if victim is None:
            return

        log.info(
            "Age-out: hard-deleting semester %s (end_date=%s)",
            victim.id,
            victim.end_date,
        )
        await self.delete(victim.id)
