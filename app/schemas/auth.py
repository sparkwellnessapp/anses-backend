from pydantic import BaseModel, Field


class LoginRequest(BaseModel):
    """Admin login payload. Single shared password.

    The password is the bcrypt-hash-comparison input — never stored or
    logged. Length cap is generous; real password is short, but the
    field accepts up to 1024 chars so a typo'd 200-char paste doesn't
    fail with a confusing 422.
    """

    password: str = Field(..., min_length=1, max_length=1024)


class TokenResponse(BaseModel):
    """JWT issued on successful login.

    The token alone is sufficient for subsequent admin requests — it
    encodes the admin role and an expiry. No refresh token; on expiry,
    the admin re-enters the password.
    """

    token: str
