"""Send a write to TickTick once, and say what became of it.

Every ``client.task`` call that changes something goes through :func:`send`.
``ticktick-py`` follows a write with a sync, and a connection can be lost with
the answer still on its way, so an error does not mean nothing changed.
"""

import logging
from typing import Any, Callable

from requests import RequestException
from ticktick.exceptions import WriteItemsFailed, WriteLanded
from urllib3.exceptions import ConnectTimeoutError, NewConnectionError

from .freshness import RATE_LIMITED, reset_freshness_state

logger = logging.getLogger(__name__)

NOT_READ_BACK = (
    "TickTick accepted this, but your tasks could not be read back afterwards. "
    "Do not send it again."
)


class WriteFailed(Exception):
    """A write that got no good answer. ``reply`` is what the tool returns."""

    def __init__(self, outcome: str, message: str):
        super().__init__(message)
        self.reply = {"outcome": outcome, "status": "error", "error": message}


def send(
    write: Callable, *args, check: str = "Read the task with ticktick_get_by_id"
) -> tuple[Any, bool]:
    """Make one write. Returns its reply, and whether local state shows it.

    When local state does not show it, nothing may be read from there: it
    still holds the task as it was before the write.

    Raises :class:`WriteFailed` when the request itself failed. ``check`` is
    how the caller finds out whether it landed all the same. Raises
    ``WriteItemsFailed`` when TickTick refused some of a batch.
    """
    # Whatever comes of it, an earlier sync says nothing about what follows,
    # and ticktick-py's own does not go through the freshness clock.
    reset_freshness_state()
    try:
        return write(*args), True
    except WriteLanded as landed:
        return landed.response, False
    except WriteItemsFailed:
        raise
    except Exception as exc:
        # ticktick-py checks its arguments before sending anything. Some of
        # requests' own errors are ValueErrors as well.
        if isinstance(exc, (ValueError, TypeError, KeyError)) and not isinstance(
            exc, RequestException
        ):
            raise
        logger.error("Write failed: %s", exc, exc_info=True)
        raise _failure(exc, check) from exc


def refused_item(failure: WriteItemsFailed, task_id: str) -> dict:
    """The reply for a batch of one task that TickTick answered with errors."""
    named = task_id in failure.failed_ids
    message = f"TickTick refused this: {failure.errors}."
    if not named:
        message += " Read the task with ticktick_get_by_id before trying again."
    return {
        "outcome": "refused" if named else "unknown",
        "status": "error",
        "error": message,
        "failed_ids": failure.failed_ids,
        "errors": failure.errors,
    }


def _failure(exc: Exception, check: str) -> WriteFailed:
    status = getattr(exc, "status", None)
    if status is not None and 400 <= status < 500:
        wait = f"{RATE_LIMITED} " if status == 429 else ""
        return WriteFailed("refused", f"TickTick refused this. Nothing was changed. {wait}({exc})")
    if _never_connected(exc):
        return WriteFailed(
            "not_sent",
            f"TickTick could not be reached, so nothing was sent. It is safe to try again. ({exc})",
        )
    return WriteFailed(
        "unknown",
        "No good answer came back, so TickTick may have made this change or may not. "
        f"{check} before trying again. ({exc})",
    )


def _never_connected(exc: Exception) -> bool:
    """True if no connection was made, so nothing can have been sent.

    Read from the cause, not the class: ``requests`` raises the same
    ``ConnectionError`` and ``ProxyError`` for one lost after sending.
    """
    reason = getattr(exc.args[0], "reason", None) if exc.args else None
    reason = getattr(reason, "original_error", reason)  # what stopped a proxy
    return isinstance(reason, (ConnectTimeoutError, NewConnectionError))
