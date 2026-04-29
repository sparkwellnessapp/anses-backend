"""Structured audit logging for admin write operations.

A single helper consumed by the certificates and semesters routers.
Each call emits one log.info("visibility_change", extra={...}) line.
No side effects beyond logging.
"""

import logging

log = logging.getLogger(__name__)


def log_visibility_change(
    *,
    entity_type: str,
    entity_id: str,
    from_value: bool | None,
    to_value: bool,
    actor: str,
    request_id: str,
    extra: dict | None = None,
) -> None:
    """Emit a structured visibility_change audit event.

    Args:
        entity_type: "semester", "certificate", or "semester_cascade"
        entity_id:   String representation of the row's PK
        from_value:  Previous is_visible value; None when unknown (bulk ops
                     where we skip a pre-fetch for efficiency)
        to_value:    New is_visible value being written
        actor:       JWT subject of the admin making the request
        request_id:  Value of the X-Request-Id header, or a generated UUID
                     if the client didn't send one
        extra:       Optional additional fields merged into the log record
                     (e.g. {"affected_certs": 75} for semester_cascade events)
    """
    payload: dict = {
        "entity_type": entity_type,
        "entity_id": entity_id,
        "from_value": from_value,
        "to_value": to_value,
        "actor": actor,
        "request_id": request_id,
    }
    if extra:
        payload.update(extra)
    log.info("visibility_change", extra=payload)
