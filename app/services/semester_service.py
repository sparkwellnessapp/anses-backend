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

from sqlalchemy import func, select, update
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
        if existing is not None and existing.status != "deleted":
            raise ValueError(f"Semester {id!r} already exists")
        reusing = existing is not None

        _request_id = request_id or str(uuid.uuid4())

        from app.services.visibility import apply_semester_visibility_change

        # Demote the current active semester BEFORE adding/modifying ours.
        # Must happen before our semester enters the session so that any
        # autoflush triggered by the SELECT does not INSERT/UPDATE our row
        # before the demotion UPDATE, which would transiently violate the
        # uq_semesters_one_active partial unique index.
        demoted = await self._demote_previous_active(new_semester_id=id)

        if reusing:
            # Re-creating a previously deleted semester: update the audit row
            # in place (same PK) rather than inserting a fresh row.
            # Two UPDATEs on the same table (demote→inactive, existing→active)
            # have no guaranteed flush order in SQLAlchemy's unit of work, so
            # flush the demotion explicitly before flipping existing→active to
            # avoid transiently violating uq_semesters_one_active.
            if demoted is not None:
                log.info(
                    "Demoted previous active semester %s to inactive "
                    "(triggered by re-created semester %s)",
                    demoted.id,
                    id,
                )
                await apply_semester_visibility_change(
                    self.session,
                    demoted,
                    False,
                    actor=actor,
                    request_id=_request_id,
                    source="lifecycle",
                )
            await self.session.flush()  # push demotion before activating existing row
            existing.label = label
            existing.start_date = start_date
            existing.end_date = end_date
            existing.drive_folder_id = drive_folder_id
            existing.status = "active"
            existing.is_visible = True
            new_semester = existing
        else:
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
            if demoted is not None:
                log.info(
                    "Demoted previous active semester %s to inactive "
                    "(triggered by new semester %s)",
                    demoted.id,
                    id,
                )
                # Cascade is_visible=False to all certs in the demoted semester,
                # in the same transaction as the demotion itself.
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

        # Reload server-side defaults (created_at, updated_at) so the caller
        # can access them without triggering a sync lazy-load after commit.
        await self.session.refresh(new_semester)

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

    async def delete(self, semester_id: str) -> str | None:
        """Admin-initiated delete of a semester.

        If the semester is already deleted, returns None immediately
        (idempotent no-op — safe for retries and concurrent requests).

        If the semester is active, promotes the most recent non-deleted
        previous semester: sets its status to 'active' and is_visible to
        True, then unconditionally flips all its certificates to
        is_visible=True.

        All DB mutations (delete + promote + cert visibility flip) are
        committed in one atomic transaction. GCS cleanup is best-effort
        outside the transaction, unchanged from before.

        Under concurrent deletes (READ COMMITTED): a second concurrent
        request will re-promote the same candidate (idempotent status
        write) and re-flip already-visible certs (idempotent UPDATE).
        Final state is consistent.

        Returns:
            The promoted semester's id, or None if no promotion occurred
            (deleted semester was inactive, or no previous semester exists).

        Raises:
            ValueError: if no semester with this id exists.
        """
        semester = await self.session.get(Semester, semester_id)
        if semester is None:
            raise ValueError(f"Semester {semester_id!r} does not exist")

        if semester.status == "deleted":
            log.info("Semester %s is already deleted; no-op", semester_id)
            return None

        was_active = semester.status == "active"

        from app.models import PublicCertificate

        await self.session.execute(
            PublicCertificate.__table__.delete().where(
                PublicCertificate.semester_id == semester_id
            )
        )
        semester.status = "deleted"

        promoted_id: str | None = None
        if was_active:
            candidate = await self._find_promotion_target(excluded_id=semester_id)
            if candidate is not None:
                promoted_id = await self._promote_to_active(candidate)
            else:
                log.info(
                    "Semester %s deleted with no previous; system entering zero-active state",
                    semester_id,
                )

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

        return promoted_id

    # ------------------------------------------------------------------
    # Internal helpers — lifecycle transitions
    # ------------------------------------------------------------------

    async def _find_promotion_target(self, *, excluded_id: str) -> Semester | None:
        """Find the most recent non-deleted semester, excluding the given id.

        Uses start_date.desc() to match the order returned by the admin
        list endpoint. This ensures the semester the backend promotes is
        exactly the one named in the frontend's confirmation dialog,
        preventing a consent mismatch.
        """
        stmt = (
            select(Semester)
            .where(Semester.status != "deleted")
            .where(Semester.id != excluded_id)
            .order_by(Semester.start_date.desc())
            .limit(1)
        )
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def _promote_to_active(self, candidate: Semester) -> str:
        """Promote a semester to active and make all its certs publicly visible.

        Sets status='active' and is_visible=True on the semester, then
        unconditionally bulk-updates all its certificates to is_visible=True.

        The cert UPDATE is direct rather than through
        apply_semester_visibility_change to bypass that function's no-op
        guard — if candidate.is_visible were already True (possible if an
        admin manually toggled an inactive semester visible), the guard
        would skip the cert cascade. Promotion must be unconditional.

        Does NOT commit. Caller owns the transaction.

        Returns the promoted semester's id.
        """
        from app.models import PublicCertificate

        candidate.status = "active"
        candidate.is_visible = True

        result = await self.session.execute(
            update(PublicCertificate)
            .where(PublicCertificate.semester_id == candidate.id)
            .values(is_visible=True, updated_at=func.now())
        )
        cert_count = result.rowcount or 0
        log.info(
            "Promoted semester %s to active; flipped %d cert(s) to is_visible=True",
            candidate.id,
            cert_count,
        )
        return candidate.id

    async def _demote_previous_active(
        self,
        *,
        new_semester_id: str,
    ) -> Semester | None:
        """Find the currently-active semester and flip it to inactive.

        The original date filter (end_date < new_semester.start_date) was
        removed when the partial unique index uq_semesters_one_active was
        added. The index enforces at-most-one-active at the DB level, so
        there is at most one candidate and its dates are irrelevant — it
        must be demoted regardless to make room for the new semester.

        Returns the demoted semester, or None (bootstrap: no prior active).
        """
        stmt = (
            select(Semester)
            .where(Semester.status == "active")
            .where(Semester.id != new_semester_id)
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
