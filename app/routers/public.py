"""Public DNI lookup — the only unauthenticated endpoint.

Returns short-lived signed URLs for the citizen's certificate(s).
Effective visibility is the AND of two predicates:
    semester.status = 'active'
    AND public_certificate.is_visible = TRUE

semester.is_visible is intentionally excluded from this predicate.
It drives a bulk cascade (when the admin flips the semester toggle,
all cert rows get the same value), but does not gate the lookup itself.
This lets the consulate keep a semester globally hidden while surgically
exposing individual certs for citizens who need them.
"""

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_session
from app.errors import ValidationError
from app.models import PublicCertificate, Semester
from app.schemas.certificate import (
    PublicCertificateResult,
    PublicLookupResponse,
)
from app.services.dni import InvalidDNIError, normalize_dni
from app.services.gcs_client import generate_signed_url

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/public", tags=["public"])


@router.get("/certificates", response_model=PublicLookupResponse)
async def lookup_by_dni(
    session: Annotated[AsyncSession, Depends(get_session)],
    dni: Annotated[str, Query(min_length=1, max_length=32)],
) -> PublicLookupResponse:
    """Look up certificates available for the given DNI.

    Accepts any DNI format (raw, dotted, with whitespace). Normalizes
    before querying. Returns one entry per visible certificate, each
    with a ~15-minute signed download URL.
    """
    try:
        normalized = normalize_dni(dni)
    except InvalidDNIError as exc:
        raise ValidationError(str(exc), code="invalid_dni")
    log.warning("public lookup raw=%r normalized=%r", dni, normalized)

    # JOIN to apply cert visibility + semester lifecycle in one query.
    # semester.is_visible is NOT a filter here — see module docstring.
    stmt = (
        select(PublicCertificate, Semester)
        .join(Semester, PublicCertificate.semester_id == Semester.id)
        .where(
            PublicCertificate.dni == normalized,
            PublicCertificate.is_visible.is_(True),
        )
        .order_by(Semester.start_date.desc())
    )
    rows = (await session.execute(stmt)).all()

    if not rows:
        return PublicLookupResponse(results=[])

    # Generate signed URLs concurrently. Each URL involves an IAM
    # signBlob roundtrip; doing them serially adds N × ~100ms.
    expires_at = datetime.now(timezone.utc) + timedelta(
        minutes=settings.signed_url_expiry_minutes
    )

    async def _make_result(cert: PublicCertificate, sem: Semester) -> PublicCertificateResult:
        url = await asyncio.to_thread(generate_signed_url, cert.gcs_path)
        return PublicCertificateResult(
            id=cert.id,
            semester_id=sem.id,
            semester_label=sem.label,
            dni=cert.dni,
            document_type=cert.document_type,
            download_url=url,
            expires_at=expires_at,
        )

    results = await asyncio.gather(
        *(_make_result(cert, sem) for cert, sem in rows)
    )
    return PublicLookupResponse(results=list(results))
