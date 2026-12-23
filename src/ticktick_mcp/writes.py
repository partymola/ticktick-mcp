"""Send a write to TickTick once, and say what became of it.

Every ``client.task`` call that changes something goes through :func:`send`.
``ticktick-py`` follows a write with a sync, so a call has two ways to fail
and only one of them means the write may be sent again.
"""

from typing import Any, Callable

from ticktick.exceptions import WriteLanded

from .freshness import reset_freshness_state

NOT_READ_BACK = (
    "TickTick accepted this, but your tasks could not be read back afterwards. "
    "Do not send it again."
)


def send(write: Callable, *args) -> tuple[Any, bool]:
    """Make one write. Returns its reply, and whether local state shows it.

    When local state does not show it, nothing may be read from there: it
    still holds the task as it was before the write.
    """
    try:
        return write(*args), True
    except WriteLanded as landed:
        reset_freshness_state()
        return landed.response, False
