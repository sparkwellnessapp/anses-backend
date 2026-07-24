"""Admin authentication.

Single-password admin scheme:
  1. Admin POSTs the password to /api/auth/login.
  2. Server bcrypt-compares it to the hash from Secret Manager (or env var fallback).
  3. On match, server issues a JWT with `exp` claim.
  4. Client sends the JWT in the Authorization: Bearer header.
  5. require_admin dependency verifies the JWT on every admin request.

No refresh tokens. On expiry, admin re-enters the password. For a
single-admin internal tool, this is the simplest design that meets
security needs.

The password hash is read dynamically from Secret Manager (with a 60-second
in-process cache) so a password reset takes effect without redeploying Cloud Run.
Falls back to settings.admin_password_hash for local dev where Secret Manager
is unreachable.
"""

from datetime import datetime, timedelta, timezone
from typing import Annotated

import bcrypt
from fastapi import Depends, Header
from jose import JWTError, jwt

from app.config import settings
from app.errors import AuthError

# Hardcoded subject — there is exactly one admin role.
_JWT_SUBJECT = "admin"


def authenticate_admin(password: str) -> bool:
    """Compare a plaintext password against the bcrypt hash.

    Reads the hash from Secret Manager with a 60-second cache so password
    resets take effect quickly without a Cloud Run restart. Falls back to
    the env-var hash for local development.
    """
    try:
        from app.services.secret_manager_client import get_latest
        hash_value = get_latest(settings.admin_password_hash_secret_name)
    except Exception:
        # Fallback for local dev where Secret Manager is not reachable.
        hash_value = settings.admin_password_hash

    if not hash_value:
        return False

    try:
        return bcrypt.checkpw(
            password.encode("utf-8"),
            hash_value.encode("utf-8"),
        )
    except (ValueError, TypeError):
        return False


def create_token() -> str:
    """Issue a signed JWT for the admin role."""
    now = datetime.now(timezone.utc)
    payload = {
        "sub": _JWT_SUBJECT,
        "iat": now,
        "exp": now + timedelta(hours=settings.jwt_expiry_hours),
    }
    return jwt.encode(payload, settings.jwt_secret, algorithm=settings.jwt_algorithm)


def _decode_token(token: str) -> dict:
    try:
        return jwt.decode(
            token,
            settings.jwt_secret,
            algorithms=[settings.jwt_algorithm],
        )
    except JWTError as exc:
        raise AuthError(f"Invalid or expired token: {exc}", code="invalid_token")


def require_admin(
    authorization: Annotated[str | None, Header()] = None,
) -> str:
    """FastAPI dependency that verifies a Bearer JWT.

    Returns the subject claim (currently always "admin") on success.
    Raises AuthError on any failure — the global handler turns that
    into a 401 with code='unauthorized' or 'invalid_token'.
    """
    if authorization is None:
        raise AuthError("Missing Authorization header", code="missing_auth")

    parts = authorization.split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        raise AuthError(
            "Authorization header must be 'Bearer <token>'",
            code="invalid_auth_format",
        )

    payload = _decode_token(parts[1])
    sub = payload.get("sub")
    if sub != _JWT_SUBJECT:
        raise AuthError("Token has invalid subject", code="invalid_token")
    return sub
