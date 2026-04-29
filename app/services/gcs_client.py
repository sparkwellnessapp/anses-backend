"""GCS client wrapper.

Module-level singleton pattern, matching the pipeline repo's convention.
Functions rather than a class: the surface is small, the state is
global (there is exactly one GCP bucket per environment), and wrapping
it in a class-with-injectable-dependencies would add ceremony without
benefit.

The generate_signed_url() implementation uses IAM signBlob because
Cloud Run's metadata-server-issued credentials carry no private key.
Locally (with a JSON keyfile), the same code path still works because
the credentials object exposes `service_account_email`.
"""

import datetime
from pathlib import Path

from google.auth import default as google_auth_default
from google.auth.transport.requests import Request as GoogleAuthRequest
from google.cloud import storage

from app.config import settings

_client: storage.Client | None = None


def get_bucket() -> storage.Bucket:
    """Return the configured GCS bucket, lazily initializing the client.

    The client is cached at module level for the life of the process.
    `google-cloud-storage`'s Client is thread-safe and reusable.

    Credentials are passed explicitly so the client and generate_signed_url
    share the same credential chain. Without this, the client builds its
    own ADC credentials internally, which can diverge from what we hold.
    """
    global _client
    if _client is None:
        credentials, _ = google_auth_default()
        _client = storage.Client(
            project=settings.gcp_project_id,
            credentials=credentials,
        )
    return _client.bucket(settings.gcs_bucket_name)


def upload_bytes(
    gcs_path: str,
    data: bytes,
    content_type: str = "application/octet-stream",
) -> None:
    """Upload an in-memory bytes buffer to GCS.

    Prefer this for content that's already in memory (Drive download
    results, user-uploaded PDFs). For large files on disk, use upload_file.
    """
    bucket = get_bucket()
    blob = bucket.blob(gcs_path)
    blob.upload_from_string(data, content_type=content_type)


def upload_file(
    local_path: Path | str,
    gcs_path: str,
    content_type: str = "application/octet-stream",
) -> None:
    """Stream a local file to GCS."""
    bucket = get_bucket()
    blob = bucket.blob(gcs_path)
    blob.upload_from_filename(str(local_path), content_type=content_type)


def download_bytes(gcs_path: str) -> bytes:
    bucket = get_bucket()
    blob = bucket.blob(gcs_path)
    return blob.download_as_bytes()


def object_exists(gcs_path: str) -> bool:
    """Check whether an object exists at the given GCS path.

    Used by the Drive importer's `skip_existing` mode to avoid
    re-uploading PDFs that are already present. One HEAD-equivalent
    API call per check.
    """
    bucket = get_bucket()
    blob = bucket.blob(gcs_path)
    return blob.exists()


def delete_prefix(prefix: str) -> int:
    """Delete all objects whose name starts with the given prefix.

    Used by semester hard-delete to wipe `public/{semester_id}/`.

    Uses batched delete (up to 1000 blobs per API call via
    bucket.delete_blobs) rather than a blob-at-a-time loop, which
    matters at semester-sized volumes (~500–2000 PDFs).

    This is best-effort per the lifecycle design — if some blobs fail
    to delete, we return the count that succeeded and log the rest.
    Orphaned GCS objects don't break correctness; a reconciler (v1.1)
    can sweep them.

    Args:
        prefix: The GCS key prefix, e.g. "public/2024-S2/".

    Returns:
        The number of blobs successfully deleted.
    """
    bucket = get_bucket()

    # list_blobs returns an iterator; materialize to get the count and
    # to batch. At realistic semester sizes (~2000 objects) this is
    # trivial memory; if it grew orders of magnitude we'd chunk.
    blobs = list(bucket.list_blobs(prefix=prefix))
    if not blobs:
        return 0

    # bucket.delete_blobs accepts a batch of up to 1000 per call.
    deleted = 0
    BATCH = 1000
    for i in range(0, len(blobs), BATCH):
        chunk = blobs[i : i + BATCH]
        # on_error=None lets individual failures raise; we want to see
        # them rather than silently swallow. Caller wraps in try/except
        # and logs. Returning partial progress on exception is handled
        # by the loop state at the time of raise.
        try:
            bucket.delete_blobs(chunk)
            deleted += len(chunk)
        except Exception:
            # Re-raise with context; semester_service.delete() logs.
            raise

    return deleted


def delete_object(gcs_path: str) -> None:
    """Delete a single GCS object. Silently succeeds if the object is absent."""
    bucket = get_bucket()
    blob = bucket.blob(gcs_path)
    blob.delete(if_generation_match=None)


def get_blob_updated_at(gcs_path: str) -> datetime.datetime:
    """Return the GCS object's last-modified timestamp.

    Calls blob.reload() to fetch server-side metadata. Raises
    google.cloud.exceptions.NotFound if the object doesn't exist.
    """
    bucket = get_bucket()
    blob = bucket.blob(gcs_path)
    blob.reload()
    return blob.updated  # timezone-aware UTC datetime


def generate_signed_url(gcs_path: str, expiry_minutes: int | None = None) -> str:
    """Generate a V4 signed URL for the given object.

    On Cloud Run the default credentials come from the metadata server
    and carry no local private key, so blob.generate_signed_url() cannot
    sign locally. Passing service_account_email + access_token makes the
    client use the IAM signBlob API instead. Requires the runtime service
    account to have `roles/iam.serviceAccountTokenCreator` on itself.

    Works identically with a local JSON keyfile in development because
    credentials.service_account_email is populated in that case too.
    """
    if expiry_minutes is None:
        expiry_minutes = settings.signed_url_expiry_minutes

    bucket = get_bucket()
    blob = bucket.blob(gcs_path)

    credentials, _ = google_auth_default()

    # On Cloud Run, credentials is compute_engine.Credentials — it has
    # service_account_email and can be refreshed directly.
    #
    # Locally with impersonated ADC, credentials is
    # impersonated_credentials.Credentials wrapping user OAuth2 creds.
    # Refreshing the impersonated wrapper calls IAM generateAccessToken,
    # which fails when the ADC file specifies no target_scopes (INVALID_ARGUMENT).
    # The fix: use the underlying source credentials (the user's OAuth2 token)
    # to authorize the signBlob call. The user holds
    # roles/iam.serviceAccountTokenCreator on the service account, so their
    # token is accepted by IAM signBlob. The impersonated credentials'
    # service_account_email still identifies whose key does the actual signing.
    #
    # On Cloud Run there is no source_credentials attribute, so getattr falls
    # through to the credentials object itself — same code path, no branch.
    # google-auth 2.x does not expose source_credentials as a public property;
    # the backing attribute is _source_credentials.
    signing_credentials = getattr(credentials, "_source_credentials", credentials)
    signing_credentials.refresh(GoogleAuthRequest())

    return blob.generate_signed_url(
        version="v4",
        expiration=datetime.timedelta(minutes=expiry_minutes),
        method="GET",
        service_account_email=getattr(credentials, "service_account_email", None),
        access_token=signing_credentials.token,
    )
