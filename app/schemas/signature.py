import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict


class SignatureResponse(BaseModel):
    """A consul signature asset returned by GET/POST /api/admin/signatures.

    `preview_url` is a short-lived V4 signed GCS URL generated at request
    time — same 15-minute window as certificate download URLs. The frontend
    uses it to render a preview thumbnail in the Signatures tab and in the
    signature selector inside SignModal.
    """

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    gcs_path: str
    preview_url: str
    preview_expires_at: datetime
    created_at: datetime


class SealResponse(BaseModel):
    """The singleton consulate seal returned by GET/PUT /api/admin/seal.

    The seal has no DB row — it lives at a fixed GCS path
    (settings.seal_gcs_path). `updated_at` comes from the GCS object's
    `updated` metadata field, fetched at request time.
    """

    gcs_path: str
    preview_url: str
    preview_expires_at: datetime
    updated_at: datetime
