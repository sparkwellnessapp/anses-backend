"""Shared semester visibility helper.

apply_semester_visibility_change is the single authoritative writer of
semester.is_visible. All code that changes semester visibility must go
through this function so the cascade to public_certificates always fires.
"""
from __future__ import annotations

from typing import Literal

from sqlalchemy import func, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import PublicCertificate, Semester
from app.routers.admin.audit import log_visibility_change


async def apply_semester_visibility_change(
    session: AsyncSession,
    semester: Semester,
    new_value: bool,
    *,
    actor: str,
    request_id: str,
    source: Literal["admin_patch", "lifecycle"],
) -> int:
    """Set semester.is_visible and cascade the new value to all certs in the semester.

    No-op if new_value already equals semester.is_visible (preserves the
    cascade-on-change semantic from PRD §8.2 — a write that doesn't change
    the value must not touch cert rows or bump their updated_at).

    Does NOT commit — caller owns the transaction.

    Returns the number of cert rows affected by the cascade (0 on no-op).
    """
    if semester.is_visible == new_value:
        return 0

    log_visibility_change(
        entity_type="semester",
        entity_id=semester.id,
        from_value=semester.is_visible,
        to_value=new_value,
        actor=actor,
        request_id=request_id,
        extra={"source": source},
    )

    semester.is_visible = new_value

    result = await session.execute(
        update(PublicCertificate)
        .where(PublicCertificate.semester_id == semester.id)
        .values(is_visible=new_value, updated_at=func.now())
    )
    affected = result.rowcount or 0

    log_visibility_change(
        entity_type="semester_cascade",
        entity_id=semester.id,
        from_value=None,
        to_value=new_value,
        actor=actor,
        request_id=request_id,
        extra={"affected_certs": affected, "source": source},
    )

    return affected
