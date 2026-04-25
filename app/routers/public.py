"""Public DNI lookup — the only unauthenticated endpoint.

Returns short-lived signed URLs for the citizen's certificate(s).
Effective visibility is the AND of three booleans:
    semester.status = 'active'
    AND semester.is_visible = TRUE
    AND public_certificate.is_visible = TRUE
"""

import asyncio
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

    # JOIN to apply both per-cert and per-semester visibility in one query.
    stmt = (
        select(PublicCertificate, Semester)
        .join(Semester, PublicCertificate.semester_id == Semester.id)
        .where(
            PublicCertificate.dni == normalized,
            PublicCertificate.is_visible.is_(True),
            Semester.status == "active",
            Semester.is_visible.is_(True),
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
            semester_id=sem.id,
            semester_label=sem.label,
            dni=cert.dni,
            download_url=url,
            expires_at=expires_at,
        )

    results = await asyncio.gather(
        *(_make_result(cert, sem) for cert, sem in rows)
    )
    return PublicLookupResponse(results=list(results))
