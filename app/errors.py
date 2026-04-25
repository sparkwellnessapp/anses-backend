"""Application error hierarchy and FastAPI exception handler.

All API errors share a common JSON shape: { "detail": str, "code": str }.
The `code` is a stable machine-readable tag the frontend can branch on
without parsing English; `detail` is the human-readable message.

Raise `AppError` (or a subclass) anywhere; the registered handler in
main.py catches them and produces the consistent response. Uncaught
exceptions become a generic 500 with code='internal_error'.
"""

from fastapi import Request
from fastapi.responses import JSONResponse


class AppError(Exception):
    """Base application error. Subclass for specific HTTP semantics."""

    http_status: int = 500
    code: str = "internal_error"

    def __init__(self, detail: str, *, code: str | None = None) -> None:
        super().__init__(detail)
        self.detail = detail
        if code is not None:
            self.code = code


class NotFoundError(AppError):
    http_status = 404
    code = "not_found"


class ConflictError(AppError):
    http_status = 409
    code = "conflict"


class ValidationError(AppError):
    """Domain-level validation error (distinct from Pydantic's request
    validation). Use when the input parses but violates a business rule
    (e.g., DNI format, date order)."""

    http_status = 400
    code = "validation_error"


class AuthError(AppError):
    http_status = 401
    code = "unauthorized"


class ForbiddenError(AppError):
    http_status = 403
    code = "forbidden"


async def app_error_handler(request: Request, exc: AppError) -> JSONResponse:
    """Single handler for every AppError subclass."""
    return JSONResponse(
        status_code=exc.http_status,
        content={"detail": exc.detail, "code": exc.code},
    )


async def unhandled_exception_handler(
    request: Request, exc: Exception
) -> JSONResponse:
    """Fallback for anything not derived from AppError.

    Logs the full traceback (FastAPI does this automatically when a
    handler raises), returns a generic 500. Internal details are NOT
    leaked to the client.
    """
    return JSONResponse(
        status_code=500,
        content={"detail": "Internal server error", "code": "internal_error"},
    )
