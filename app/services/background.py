"""Fire-and-forget task launcher that actually holds onto its tasks.

`asyncio.create_task` returns a Task the event loop only *weakly*
references. Calling it without keeping the result — which every job
service here used to do — means the task can be garbage-collected
mid-execution, silently, with no traceback. A job row left at 'pending'
this way blocks its semester forever: the submit endpoints reject a new
job while one is 'pending' or 'running', and the startup sweeper is the
only thing that clears it.

`spawn` keeps a strong reference until the task finishes and logs any
exception that escapes, so a crashed background job is visible in Cloud
Logging rather than swallowed.
"""

import asyncio
import logging
from collections.abc import Coroutine
from typing import Any

log = logging.getLogger(__name__)

# Strong references to in-flight tasks. Entries remove themselves on
# completion via the done callback below.
_running: set[asyncio.Task] = set()


def spawn(coro: Coroutine[Any, Any, Any], *, name: str) -> asyncio.Task:
    """Schedule `coro` on the running loop and retain it until it finishes."""
    task = asyncio.create_task(coro, name=name)
    _running.add(task)
    task.add_done_callback(_on_done)
    return task


def _on_done(task: asyncio.Task) -> None:
    _running.discard(task)
    if task.cancelled():
        log.warning("Background task %s was cancelled", task.get_name())
        return
    exc = task.exception()
    if exc is not None:
        log.error(
            "Background task %s raised %s",
            task.get_name(),
            type(exc).__name__,
            exc_info=exc,
        )
