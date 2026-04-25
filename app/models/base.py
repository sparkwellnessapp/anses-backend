from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    """Shared declarative base for all ORM models in this repo.

    Kept deliberately minimal. Any cross-cutting concerns (soft-delete,
    tenant scoping, etc.) should be added via mixins, not here.
    """
