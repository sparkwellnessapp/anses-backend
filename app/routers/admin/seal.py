"""Admin seal asset route.

The consulate seal is a singleton PNG at a fixed GCS path
(settings.seal_gcs_path). There is no DB row — GCS is the source of truth.

GET  /api/admin/seal  — fetch metadata + preview URL for the current seal
PUT  /api/admin/seal  — replace the seal PNG
"""

from datetime import datetime, timedelta, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, File, UploadFile

from app.auth import require_admin
from app.config import settings
from app.errors import NotFoundError, ValidationError
from app.schemas.signature import SealResponse
from app.services import gcs_client

router = APIRouter(
    prefix="/api/admin",
    tags=["admin", "seal"],
    dependencies=[Depends(require_admin)],
)

_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def _build_seal_response() -> SealResponse:
    """Fetch current seal metadata from GCS and return a SealResponse."""
    gcs_path = settings.seal_gcs_path
    updated_at = gcs_client.get_blob_updated_at(gcs_path)
    url = gcs_client.generate_signed_url(gcs_path)
    expires_at = datetime.now(timezone.utc) + timedelta(
        minutes=settings.signed_url_expiry_minutes
    )
    return SealResponse(
        gcs_path=gcs_path,
        preview_url=url,
        preview_expires_at=expires_at,
        updated_at=updated_at,
    )


@router.get("/seal", response_model=SealResponse)
async def get_seal() -> SealResponse:
    """Return the current consulate seal's GCS metadata and a preview URL.

    Returns 404 if no seal has been uploaded yet.
    """
    try:
        return _build_seal_response()
    except Exception as exc:
        from google.cloud.exceptions import NotFound as GCSNotFound

        if isinstance(exc, GCSNotFound):
            raise NotFoundError("No seal has been uploaded yet")
        raise


@router.put("/seal", response_model=SealResponse)
async def replace_seal(
    file: Annotated[UploadFile, File()],
) -> SealResponse:
    """Replace the consulate seal PNG.

    Validates magic bytes and size, then overwrites the fixed GCS object.
    Returns the updated SealResponse with a fresh preview URL.
    """
    data = await file.read()

    if len(data) > settings.signature_max_bytes:
        raise ValidationError(
            f"File too large ({len(data)} bytes; max {settings.signature_max_bytes})"
        )
    if not data.startswith(_PNG_MAGIC):
        raise ValidationError("File is not a valid PNG (magic bytes mismatch)")

    gcs_client.upload_bytes(settings.seal_gcs_path, data, content_type="image/png")
    return _build_seal_response()
