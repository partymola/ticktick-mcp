"""What the tools leave out of the tasks they return.

``compact_task`` makes a row of the list tools
(``ticktick_get_tasks_from_project``, ``ticktick_filter_tasks``), whose full
task sets are large enough to exceed the client's result cap. A row is for
browsing: it drops the heavy blobs (``content``, ``desc``, checklist
``items``), the sync metadata, and every field that is empty or holds its
default. ``written_task`` makes the reply to a create or an update.

The whole of any single task stays reachable via ``ticktick_get_by_id``.
``ticktick_update_task`` takes an id and the fields to change, and reads the
rest of the task itself, so a row needs nothing for its sake.
"""

import logging
from datetime import date
from typing import Any, Optional

from .helpers import _parse_due_date, format_response

logger = logging.getLogger(__name__)

DETAIL_TITLES = "titles"
DETAIL_COMPACT = "compact"
DETAIL_FULL = "full"
VALID_DETAILS = (DETAIL_TITLES, DETAIL_COMPACT, DETAIL_FULL)

# The fields a row can carry, beside contentPreview.
COMPACT_FIELDS = (
    "id",
    "projectId",
    "title",
    "dueDate",
    "startDate",
    "completedTime",
    "priority",
    "status",
    "isAllDay",
    "timeZone",
    "tags",
)

# TickTick's own record keeping. It says nothing about the task to a caller,
# and ``ticktick_update_task`` cannot set any of it.
SYNC_FIELDS = frozenset({"etag", "etimestamp", "creator", "createdTime", "modifiedTime"})

CONTENT_PREVIEW_CHARS = 200

# Counts the characters of the text the tool returns, and is meant to keep the
# result under the client's result cap. 40000 is meant to sit below the
# client's character-based first check of that cap, with headroom.
DEFAULT_CHAR_BUDGET = 40000

# Room reserved for the appended truncation note when trimming to budget.
_NOTE_RESERVE = 1000


def normalise_detail(detail: Any) -> str:
    """Return a validated detail level.

    Accepts one of ``VALID_DETAILS`` in any case (and ``None`` ->
    ``"compact"``). Raises ``ValueError`` on anything else so callers never
    silently fall back to the wrong level.
    """
    norm = detail or DETAIL_COMPACT
    if isinstance(norm, str) and norm.strip().lower() in VALID_DETAILS:
        return norm.strip().lower()
    raise ValueError(f"Invalid detail {detail!r}. Use 'titles', 'compact' or 'full'.")


def _content_preview(task: dict) -> str:
    """First ``CONTENT_PREVIEW_CHARS`` of ``content`` (``""`` if none)."""
    content = task.get("content")
    if not content:
        return ""
    text = str(content)
    if len(text) <= CONTENT_PREVIEW_CHARS:
        return text
    return text[:CONTENT_PREVIEW_CHARS] + "..."


def compact_task(task: dict, project_id: Optional[str] = None, preview: bool = True) -> dict:
    """Reduce a full task dict to a row of a list.

    ``project_id`` is the project the caller asked for, which its rows do not
    repeat. A start is left out only when it is the due date, so that a task
    running over several days never looks like one on a single day.
    """
    if not isinstance(task, dict):
        return task
    out = {k: task[k] for k in COMPACT_FIELDS if task.get(k) or (k == "title" and k in task)}
    if out.get("startDate") == out.get("dueDate"):
        out.pop("startDate", None)
    if not out.get("status"):  # a reopened task can still hold one
        out.pop("completedTime", None)
    if out.get("projectId") == project_id:
        out.pop("projectId", None)
    if preview and (text := _content_preview(task)):
        out["contentPreview"] = text
    # Defensive: never drop verification warnings if a caller attached them.
    if "_verification_warnings" in task:
        out["_verification_warnings"] = task["_verification_warnings"]
    return out


def written_task(reply: dict, sent: dict) -> dict:
    """The task TickTick answered a write with, less what the caller knows.

    ``content`` goes only when it is what the caller sent: one they did not
    name may have been changed elsewhere since they read it. Every other field
    a caller can set stays, empty or not: few of them are compared after a
    write, so the reply can be the only sign that one did not take.
    """
    out = {k: v for k, v in reply.items() if k not in SYNC_FIELDS}
    if "content" in sent and out.get("content") == sent["content"]:
        out.pop("content", None)
    return out


def _due_sort_key(task: Any):
    """Sort key ordering tasks soonest-due first, undated tasks last."""
    parsed = _parse_due_date(task.get("dueDate")) if isinstance(task, dict) else None
    return (parsed is None, parsed or date.min)


def render_task_list(
    tasks: Any,
    detail: str = DETAIL_COMPACT,
    char_budget: int = DEFAULT_CHAR_BUDGET,
    stale_note: Optional[str] = None,
    project_id: Optional[str] = None,
) -> str:
    """Serialise a task list for an MCP list tool.

    ``detail="full"`` returns the raw objects unchanged, byte-for-byte what
    ``format_response`` gives for them. ``detail="compact"`` (the default)
    returns a ``compact_task`` row for each, and ``detail="titles"`` the same
    rows without the preview. If the rows would still exceed ``char_budget``,
    the soonest-due ones up to the budget are returned, with an explicit
    truncation note. Nothing is ever dropped silently.
    ``stale_note`` becomes a last element of its own in every view.
    """
    # Defensive: callers pass lists, but never crash on a stray shape.
    if not isinstance(tasks, list):
        return format_response(tasks)

    last = [{"_stale_note": stale_note}] if stale_note else []
    if detail == DETAIL_FULL:
        return format_response(tasks + last)

    compacted = [compact_task(t, project_id, preview=detail != DETAIL_TITLES) for t in tasks]
    rendered = format_response(compacted + last)
    if len(rendered) <= char_budget:
        return rendered

    # Over budget: keep soonest-due tasks, append an explicit omission note.
    ordered = sorted(compacted, key=_due_sort_key)
    kept: list = []
    for item in ordered:
        if len(format_response(kept + [item] + last)) > char_budget - _NOTE_RESERVE:
            break
        kept.append(item)

    # Safety: never return zero tasks just because one was unusually large.
    if not kept and ordered:
        kept.append(ordered[0])

    omitted = len(compacted) - len(kept)
    shorter = "" if detail == DETAIL_TITLES else 'detail="titles", '
    note = {
        "_truncation_note": (
            f"Returned {len(kept)} of {len(compacted)} tasks (soonest-due first); {omitted} "
            f"omitted to stay under the {char_budget}-char budget. Reach the rest with {shorter}"
            "a narrower ticktick_filter_tasks query, or ticktick_get_by_id for one open task."
        ),
        "_returned_count": len(kept),
        "_omitted_count": omitted,
        "_total_count": len(compacted),
    }
    return format_response(kept + [note] + last)
