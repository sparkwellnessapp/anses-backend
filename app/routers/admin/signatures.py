"""Admin signature asset routes.

Manages the consul signature PNGs stored in GCS and recorded in
`consul_signatures`. The admin can upload new PNGs, list existing ones
(each with a 15-minute preview URL), and delete obsolete ones.

PNG-only validation: first 8 bytes must match the PNG magic sequence.
Size cap: settings.signature_max_bytes (default 5 MB).
"""

import uuid
from datetime import datetime, timedelta, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, UploadFile, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import require_admin
from app.config import settings
from app.database import get_session
from app.errors import NotFoundError, ValidationError
from app.models import Signature
from app.schemas.signature import SignatureResponse
from app.services import gcs_client

router = APIRouter(
    prefix="/api/admin",
    tags=["admin", "signatures"],
    dependencies=[Depends(require_admin)],
)

_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def _build_response(sig: Signature) -> SignatureResponse:
    """Build a SignatureResponse with a fresh signed URL for sig."""
    url = gcs_client.generate_signed_url(sig.gcs_path)
    expires_at = datetime.now(timezone.utc) + timedelta(
        minutes=settings.signed_url_expiry_minutes
    )
    return SignatureResponse(
        id=sig.id,
        name=sig.name,
        gcs_path=sig.gcs_path,
        preview_url=url,
        preview_expires_at=expires_at,
        created_at=sig.created_at,
    )


@router.get("/signatures", response_model=list[SignatureResponse])
async def list_signatures(
    session: Annotated[AsyncSession, Depends(get_session)],
) -> list[SignatureResponse]:
    """Return all active signatures, newest first."""
    result = await session.execute(
        select(Signature)
        .where(Signature.is_active.is_(True))
        .order_by(Signature.created_at.desc())
    )
    return [_build_response(sig) for sig in result.scalars().all()]


@router.post(
    "/signatures",
    response_model=SignatureResponse,
    status_code=status.HTTP_201_CREATED,
)
async def upload_signature(
    session: Annotated[AsyncSession, Depends(get_session)],
    name: Annotated[str, Form(min_length=1, max_length=255)],
    file: Annotated[UploadFile, File()],
) -> SignatureResponse:
    """Upload a new signature PNG asset.

    Validates magic bytes (PNG only) and file size before storing in GCS.
    Returns the new signature record with a 15-minute preview URL.
    """
    data = await file.read()

    if len(data) > settings.signature_max_bytes:
        raise ValidationError(
            f"File too large ({len(data)} bytes; max {settings.signature_max_bytes})"
        )
    if not data.startswith(_PNG_MAGIC):
        raise ValidationError("File is not a valid PNG (magic bytes mismatch)")

    sig_id = uuid.uuid4()
    gcs_path = f"assets/signatures/{sig_id}.png"
    gcs_client.upload_bytes(gcs_path, data, content_type="image/png")

    sig = Signature(id=sig_id, name=name.strip(), gcs_path=gcs_path)
    session.add(sig)
    await session.commit()
    await session.refresh(sig)

    return _build_response(sig)


@router.delete("/signatures/{signature_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_signature(
    signature_id: uuid.UUID,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> None:
    """Permanently delete a signature: removes the GCS object and DB row."""
    sig = await session.get(Signature, signature_id)
    if sig is None:
        raise NotFoundError(f"Signature {signature_id} not found")

    try:
        gcs_client.delete_object(sig.gcs_path)
    except Exception:
        # GCS object missing is acceptable — the DB row is the authority.
        pass

    await session.delete(sig)
    await session.commit()
