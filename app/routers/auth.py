from typing import Annotated

from fastapi import APIRouter, Depends, status

from app.auth import authenticate_admin, create_token, require_admin
from app.errors import AuthError
from app.schemas.auth import LoginRequest, TokenResponse

router = APIRouter(prefix="/api/auth", tags=["auth"])


@router.post("/login", response_model=TokenResponse)
async def login(body: LoginRequest) -> TokenResponse:
    if not authenticate_admin(body.password):
        # Generic "Invalid credentials" — never disclose whether the
        # password was wrong vs. some hash configuration issue.
        raise AuthError("Invalid credentials", code="invalid_credentials")
    return TokenResponse(token=create_token())


@router.post("/verify", status_code=status.HTTP_204_NO_CONTENT)
async def verify(_: Annotated[str, Depends(require_admin)]) -> None:
    """Return 204 if the bearer token is valid; 401 otherwise.

    The frontend uses this to validate stored tokens on app boot —
    cheaper than waiting for the first real request to fail.
    """
    return None
