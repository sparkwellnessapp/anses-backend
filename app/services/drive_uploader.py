"""Google Drive upload helpers for the sign-job pipeline.

Handles:
  - Folder validation (exists + writable)
  - Listing existing files in a folder (for collision detection)
  - Uploading a PDF with retry (3 attempts, 1s/2s/4s backoff)
  - Append-mode suffix numbering: finds the max N among files matching
    `^<stem> \\((\\d+)\\)\\.pdf$`, writes as `<stem> (N+1).pdf`
    (macOS Finder style: first collision → (2), not (1))

All Drive API calls are synchronous (`googleapiclient`). Callers
async-wrap via `asyncio.to_thread`.

Retry policy: 3 attempts, backoff 1s → 2s → 4s.
Retryable HTTP codes: 429, 403, 500, 502, 503, 504.
"""

from __future__ import annotations

import io
import logging
import re
import time
from typing import Any

import httplib2
import google_auth_httplib2
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseUpload

log = logging.getLogger(__name__)

# drive scope (full) is required to:
#  - list files in a shared folder the app didn't create
#  - delete files uploaded by other means
DRIVE_SCOPES = ["https://www.googleapis.com/auth/drive"]


def get_drive_credentials() -> Any:
    """Return ADC credentials scoped for Drive read+write."""
    from google.auth import default as google_auth_default

    credentials, _ = google_auth_default(scopes=DRIVE_SCOPES)
    return credentials

_RETRYABLE_CODES = {429, 403, 500, 502, 503, 504}
_RETRY_DELAYS = (1, 2, 4)  # seconds


def _build_service(credentials: Any) -> Any:
    """Build a thread-local Drive service. Call once per thread."""
    http = httplib2.Http()
    authorized_http = google_auth_httplib2.AuthorizedHttp(credentials, http=http)
    return build("drive", "v3", http=authorized_http, cache_discovery=False)


# ---------------------------------------------------------------------------
# Folder validation
# ---------------------------------------------------------------------------


def validate_folder(credentials: Any, folder_id: str) -> tuple[bool, bool, str]:
    """Check that a Drive folder exists and is writable.

    Returns:
        (valid, writable, folder_name)
        - valid:       folder exists and is accessible
        - writable:    capabilities.canAddChildren is True
        - folder_name: human-readable name, or "" on failure
    """
    service = _build_service(credentials)
    try:
        meta = (
            service.files()
            .get(
                fileId=folder_id,
                fields="id,name,capabilities/canAddChildren",
                supportsAllDrives=True,
            )
            .execute()
        )
    except Exception:
        log.debug("validate_folder: cannot access folder %s", folder_id)
        return False, False, ""

    name = meta.get("name", "")
    writable = bool(meta.get("capabilities", {}).get("canAddChildren", False))
    return True, writable, name


# ---------------------------------------------------------------------------
# Collision detection
# ---------------------------------------------------------------------------


def list_files_in_folder(credentials: Any, folder_id: str) -> list[dict]:
    """Return all PDF file descriptors inside a Drive folder (non-recursive).

    Each dict has keys: id, name.
    """
    service = _build_service(credentials)
    files: list[dict] = []
    page_token: str | None = None

    while True:
        resp = (
            service.files()
            .list(
                q=(
                    f"'{folder_id}' in parents and trashed=false"
                    " and mimeType='application/pdf'"
                ),
                fields="nextPageToken, files(id, name)",
                pageToken=page_token,
                pageSize=1000,
                supportsAllDrives=True,
                includeItemsFromAllDrives=True,
            )
            .execute()
        )
        files.extend(resp.get("files", []))
        page_token = resp.get("nextPageToken")
        if not page_token:
            break

    return files


# ---------------------------------------------------------------------------
# Suffix numbering for always-append mode
# ---------------------------------------------------------------------------


def _next_append_name(existing_names: set[str], base_name: str) -> str:
    """Compute the next append-mode filename.

    Follows macOS Finder numbering: the first collision produces (2), not (1).

    Given existing_names = {"cert.pdf", "cert (2).pdf", "cert (3).pdf"}
    and base_name = "cert.pdf", returns "cert (4).pdf".

    If base_name itself is not in existing_names, returns base_name unchanged
    (no collision — write without suffix).
    """
    if base_name not in existing_names:
        return base_name

    stem = base_name[:-4] if base_name.lower().endswith(".pdf") else base_name
    pattern = re.compile(r"^" + re.escape(stem) + r" \((\d+)\)\.pdf$", re.IGNORECASE)

    max_n = 0
    for name in existing_names:
        m = pattern.match(name)
        if m:
            n = int(m.group(1))
            if n > max_n:
                max_n = n

    # macOS Finder: if no numbered variants exist (max_n=0), treat N=1 as the
    # baseline so the first collision produces (2), not (1).
    effective_n = max(1, max_n)
    return f"{stem} ({effective_n + 1}).pdf"


# ---------------------------------------------------------------------------
# Upload with retry
# ---------------------------------------------------------------------------


def _upload_once(
    service: Any,
    folder_id: str,
    filename: str,
    pdf_bytes: bytes,
) -> str:
    """Upload pdf_bytes as filename in folder_id. Returns the new Drive file ID."""
    media = MediaIoBaseUpload(
        io.BytesIO(pdf_bytes),
        mimetype="application/pdf",
        resumable=False,
    )
    file_meta = {"name": filename, "parents": [folder_id]}
    result = (
        service.files()
        .create(
            body=file_meta,
            media_body=media,
            fields="id",
            supportsAllDrives=True,
        )
        .execute()
    )
    return result["id"]


class DriveUploadError(RuntimeError):
    """Raised when all retry attempts are exhausted."""


def upload_pdf(
    credentials: Any,
    *,
    folder_id: str,
    filename: str,
    pdf_bytes: bytes,
) -> str:
    """Upload a PDF to Drive with retries.

    Returns:
        The Drive file ID of the newly created file.

    Raises:
        DriveUploadError: After 3 failed attempts.
    """
    service = _build_service(credentials)

    last_exc: Exception | None = None
    for attempt, delay in enumerate((*_RETRY_DELAYS, None), start=1):
        try:
            file_id = _upload_once(service, folder_id, filename, pdf_bytes)
            return file_id
        except Exception as exc:
            last_exc = exc
            status = getattr(getattr(exc, "resp", None), "status", None)
            if status is not None:
                status = int(status)
            body = getattr(exc, "content", None) or getattr(exc, "reason", None)
            retryable = status in _RETRYABLE_CODES if status is not None else True
            if not retryable or delay is None:
                log.error(
                    "upload_pdf: attempt %d failed (status=%s body=%r) — NOT retrying",
                    attempt,
                    status,
                    body,
                )
                break
            log.warning(
                "upload_pdf: attempt %d failed (status=%s body=%r), retrying in %ds",
                attempt,
                status,
                body,
                delay,
            )
            time.sleep(delay)

    raise DriveUploadError(
        f"Drive upload of {filename!r} failed after {len(_RETRY_DELAYS) + 1} attempts"
    ) from last_exc
