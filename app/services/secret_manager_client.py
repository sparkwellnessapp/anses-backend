"""Secret Manager client with 60-second in-process cache.

60s cache means a password reset takes effect within one cache window
without requiring a Cloud Run restart. Local dev falls back to env vars
when Secret Manager is unreachable (caller catches the exception).
"""

import logging
import time

from google.cloud import secretmanager

from app.config import settings

log = logging.getLogger(__name__)
_cache: dict[str, tuple[str, float]] = {}
_CACHE_TTL = 60.0


def get_latest(secret_name: str) -> str:
    """Fetch the latest version of a secret, using a 60-second cache."""
    now = time.monotonic()
    if secret_name in _cache:
        value, cached_at = _cache[secret_name]
        if now - cached_at < _CACHE_TTL:
            return value
    client = secretmanager.SecretManagerServiceClient()
    name = f"projects/{settings.gcp_project_id}/secrets/{secret_name}/versions/latest"
    response = client.access_secret_version(request={"name": name})
    value = response.payload.data.decode("utf-8")
    _cache[secret_name] = (value, now)
    return value


def add_version(secret_name: str, value: str) -> None:
    """Add a new secret version. Requires roles/secretmanager.secretVersionAdder."""
    client = secretmanager.SecretManagerServiceClient()
    parent = f"projects/{settings.gcp_project_id}/secrets/{secret_name}"
    client.add_secret_version(
        request={"parent": parent, "payload": {"data": value.encode("utf-8")}}
    )
    _cache.pop(secret_name, None)  # invalidate so next auth check reads the new hash
    log.info("Secret %r updated, cache cleared", secret_name)
