import asyncio
import hashlib
import secrets
import time
from datetime import datetime, timedelta, timezone
from typing import Annotated

import bcrypt
from fastapi import APIRouter, Depends, Request, status
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import authenticate_admin, create_token, require_admin
from app.config import settings
from app.database import get_session
from app.errors import AuthError, ValidationError
from app.models.password_reset_token import PasswordResetToken
from app.schemas.auth import LoginRequest, TokenResponse

router = APIRouter(prefix="/api/auth", tags=["auth"])


@router.post("/login", response_model=TokenResponse)
async def login(body: LoginRequest) -> TokenResponse:
    if not authenticate_admin(body.password):
        raise AuthError("Invalid credentials", code="invalid_credentials")
    return TokenResponse(token=create_token())


@router.post("/verify", status_code=status.HTTP_204_NO_CONTENT)
async def verify(_: Annotated[str, Depends(require_admin)]) -> None:
    """Return 204 if the bearer token is valid; 401 otherwise."""
    return None


# ---------------------------------------------------------------------------
# Password reset
# ---------------------------------------------------------------------------

# In-memory rate limiter. Per-instance — not strictly enforced on multi-instance
# Cloud Run deployments (each instance has its own counter). Acceptable for v1
# of a single-admin system where the recipient email is hardcoded.
_rate_store: dict[str, float] = {}
_RATE_WINDOW = 900.0  # 15 minutes


def _rate_limit_ok(ip: str) -> bool:
    now = time.monotonic()
    if now - _rate_store.get(ip, 0.0) < _RATE_WINDOW:
        return False
    _rate_store[ip] = now
    return True


def _generate_token() -> tuple[str, str]:
    """Returns (raw_token, sha256_hex_hash)."""
    raw = secrets.token_urlsafe(32)
    return raw, hashlib.sha256(raw.encode()).hexdigest()


@router.post("/forgot-password", status_code=202)
async def forgot_password(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> dict:
    """Send a password reset email to the configured admin address."""
    client_ip = (
        request.headers.get("X-Forwarded-For", request.client.host)
        .split(",")[0]
        .strip()
    )
    if not _rate_limit_ok(client_ip):
        return {"detail": "accepted"}

    raw_token, token_hash = _generate_token()
    now = datetime.now(timezone.utc)
    session.add(PasswordResetToken(
        token_hash=token_hash,
        expires_at=now + timedelta(seconds=settings.password_reset_token_ttl_seconds),
    ))
    await session.commit()

    reset_link = f"{settings.frontend_url}/admin/reset-password?token={raw_token}"
    # No try/except: if email sending fails (misconfiguration, quota, expired key),
    # raise a 500 so the operator sees a real failure rather than a silent no-op.
    # Enumeration-resistance is not needed here — the recipient is hardcoded.
    from app.services.email_sender import send_password_reset_email
    await asyncio.to_thread(send_password_reset_email, settings.gmail_sender_email, reset_link)

    return {"detail": "accepted"}


class ResetPasswordRequest(BaseModel):
    token: str
    new_password: str


@router.post("/reset-password")
async def reset_password(
    body: ResetPasswordRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> dict:
    """Validate a reset token and update the admin password in Secret Manager."""
    if len(body.new_password) < settings.password_min_length:
        raise ValidationError(
            f"La contraseña debe tener al menos {settings.password_min_length} caracteres.",
            code="password_too_short",
        )

    token_hash = hashlib.sha256(body.token.encode()).hexdigest()
    now = datetime.now(timezone.utc)

    token_row = (
        await session.execute(
            select(PasswordResetToken).where(PasswordResetToken.token_hash == token_hash)
        )
    ).scalar_one_or_none()

    if token_row is None or token_row.expires_at.replace(tzinfo=timezone.utc) < now or token_row.used_at is not None:
        raise ValidationError(
            "El enlace es inválido, ha expirado o ya fue usado.", code="invalid_token"
        )

    new_hash = bcrypt.hashpw(body.new_password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")
    from app.services.secret_manager_client import add_version
    add_version(settings.admin_password_hash_secret_name, new_hash)

    token_row.used_at = now.replace(tzinfo=None)
    await session.commit()

    return {"detail": "ok"}
