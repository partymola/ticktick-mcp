"""Compact rendering for the list-returning task tools.

The list tools (``ticktick_get_tasks_from_project``, ``ticktick_filter_tasks``)
can return large task sets whose ``content`` blobs dominate the payload, enough
to exceed the client's result cap and force a dump-to-disk fallback. Compact
mode keeps the light, browsing-relevant fields plus a short ``contentPreview``
and drops the heavy blobs (``content``, ``desc``, checklist ``items``) and
bulky sync metadata (``etag``, ``modifiedTime``, ``creator`` ...).

Full content for any single task stays reachable via ``ticktick_get_by_id``.

Compact mode is for browsing/listing ONLY. ``ticktick_update_task`` takes an id
and the fields to change, and reads the rest of the task itself.
"""

import logging
from datetime import date
from typing import Any, Optional

from .helpers import _parse_due_date, format_response

logger = logging.getLogger(__name__)

DETAIL_COMPACT = "compact"
DETAIL_FULL = "full"
VALID_DETAILS = (DETAIL_COMPACT, DETAIL_FULL)

# Light fields kept verbatim in compact mode. Everything else -- notably the
# heavy content/desc/items blobs and bulky metadata (etag, modifiedTime,
# createdTime, creator, sortOrder, kind, focusSummaries ...) -- is dropped;
# the full object stays reachable via ticktick_get_by_id.
COMPACT_FIELDS = (
    "id",
    "projectId",
    "title",
    "dueDate",
    "startDate",
    "priority",
    "status",
    "isAllDay",
    "timeZone",
    "tags",
)

CONTENT_PREVIEW_CHARS = 200

# Counts the characters of the text the tool returns, and is meant to keep the
# result under the client's result cap. 40000 is meant to sit below the
# client's character-based first check of that cap, with headroom.
DEFAULT_CHAR_BUDGET = 40000

# Room reserved for the appended truncation note when trimming to budget.
_NOTE_RESERVE = 1000


def normalise_detail(detail: Any) -> str:
    """Return a validated detail level.

    Accepts case-insensitive ``"compact"`` / ``"full"`` (and ``None`` ->
    ``"compact"``). Raises ``ValueError`` on anything else so callers never
    silently fall back to the wrong level.
    """
    norm = detail or DETAIL_COMPACT
    if not isinstance(norm, str):
        raise ValueError(f"Invalid detail {detail!r}. Use 'compact' or 'full'.")
    norm = norm.strip().lower()
    if norm not in VALID_DETAILS:
        raise ValueError(f"Invalid detail {detail!r}. Use 'compact' or 'full'.")
    return norm


def _content_preview(task: dict) -> str:
    """First ``CONTENT_PREVIEW_CHARS`` of ``content`` (``""`` if none)."""
    content = task.get("content")
    if not content:
        return ""
    text = str(content)
    if len(text) <= CONTENT_PREVIEW_CHARS:
        return text
    return text[:CONTENT_PREVIEW_CHARS] + "..."


def compact_task(task: dict) -> dict:
    """Reduce a full task dict to its compact, browsing-friendly form."""
    if not isinstance(task, dict):
        return task
    out = {k: task[k] for k in COMPACT_FIELDS if k in task}
    out["contentPreview"] = _content_preview(task)
    # Defensive: never drop verification warnings if a caller attached them.
    if "_verification_warnings" in task:
        out["_verification_warnings"] = task["_verification_warnings"]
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
) -> str:
    """Serialise a task list for an MCP list tool.

    ``detail="full"`` returns the raw objects unchanged, byte-for-byte what
    ``format_response`` gives for them. ``detail="compact"``
    (the default) drops heavy fields and, if the compact payload would still
    exceed ``char_budget``, returns the soonest-due tasks up to the budget and
    appends an explicit truncation note. Nothing is ever dropped silently.
    ``stale_note`` becomes a last element of its own in either view.
    """
    # Defensive: callers pass lists, but never crash on a stray shape.
    if not isinstance(tasks, list):
        return format_response(tasks)

    last = [{"_stale_note": stale_note}] if stale_note else []
    if detail == DETAIL_FULL:
        return format_response(tasks + last)

    compacted = [compact_task(t) for t in tasks]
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
    note = {
        "_truncation_note": (
            f"Returned {len(kept)} of {len(compacted)} active tasks (soonest-due "
            f"first); {omitted} omitted to stay under the {char_budget}-char "
            "compact budget. Reach the rest with a narrower ticktick_filter_tasks "
            'query, detail="full", or ticktick_get_by_id for a specific task.'
        ),
        "_returned_count": len(kept),
        "_omitted_count": omitted,
        "_total_count": len(compacted),
    }
    return format_response(kept + [note] + last)
