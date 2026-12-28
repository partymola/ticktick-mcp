"""
MCP tools for tracking which TickTick task completions have been processed
by domain agents.

Tools:
    ticktick_get_unprocessed_completions -- returns completed tasks not yet seen
    ticktick_mark_completion_processed   -- marks one task as seen
"""

import datetime
import logging
from typing import Optional

from tzlocal import get_localzone

from ..client import TickTickClientSingleton
from ..compact import SYNC_FIELDS
from ..completion_db import get_processed_ids_for_project, init_db, is_processed, mark_processed
from ..freshness import when_to_retry
from ..helpers import ToolLogicError, format_response, require_ticktick_client
from ..mcp_instance import mcp
from ..projects import PROJECT_UNVERIFIABLE, confirm_project_id
from ..tools.filter_tools import PeriodFilter, PropertyFilter, TaskFilterer


def _resolve_completion_project(project_id: str):
    """Resolve ``project_id`` to a real project id, or return an error payload.

    Returns ``(resolved_id, None)`` or ``(None, error_json)``.

    Stricter than the other surfaces because this value is the completion
    database's key: an unresolved one writes a row no later id-keyed read can
    find and no tool can repair, whereas elsewhere it is merely passed on. A
    failed refresh is reported separately from a genuine
    miss, so a caller is never told a project does not exist when the truth is
    that the list could not be checked.
    """
    try:
        client = TickTickClientSingleton.get_client()
        resolved, verdict = confirm_project_id(client, project_id)
    except ToolLogicError as exc:
        return None, format_response({"error": str(exc), "status": "error"})

    if verdict == PROJECT_UNVERIFIABLE:
        return None, format_response(
            {
                "outcome": "project_list_unverifiable",
                "status": "error",
                "error": (
                    "Could not read the project list, so this project reference "
                    "could not be confirmed. It is the completion database's key, "
                    f"so it is not written on a guess. {when_to_retry()}"
                ),
            }
        )
    if verdict is None:
        return resolved, None
    # Unconditional, matching the filter tool: a verdict neither site
    # recognises must refuse, not key a completion row on an unresolved value.
    return None, format_response(
        {
            "status": "error",
            "error": (
                f"No project matches {project_id!r}. List them with "
                "ticktick_get_all(search='projects')."
            ),
        }
    )


@mcp.tool(structured_output=False)
@require_ticktick_client
async def ticktick_get_unprocessed_completions(
    project_id: str,
    days: int = 30,
) -> str:
    """List a project's completed tasks that nobody has marked as processed.

    Call it once per project at the start of a conversation. Read each task's
    ``content``, where a note may be waiting, act on it, then call
    ``ticktick_mark_completion_processed``.

    These are mostly tasks completed elsewhere, as in the TickTick app, because
    ``ticktick_complete_task`` records its own. A recurring task's completed
    instance appears here whoever completed it.

    Args:
        project_id (str): The project's ID or name.
        days (int): How many days back to look. Default 30.

    Returns:
        JSON list of tasks (may be empty). A field left out is empty, so a
        task without ``content``, ``desc`` or ``items`` has no note. The
        exceptions are ``createdTime``, ``modifiedTime`` and TickTick's other
        sync fields, which never show.
        Error: ``{"error": "...", "status": "error"}``.
    """
    init_db()
    project_id, error = _resolve_completion_project(project_id)
    if error is not None:
        return error

    tz = get_localzone()
    end_dt = datetime.datetime.now(tz)
    start_dt = end_dt - datetime.timedelta(days=days)

    completion_filter = PeriodFilter(
        start_date=start_dt.isoformat(),
        end_date=end_dt.isoformat(),
        tz=tz,
    )
    property_filter = PropertyFilter(
        status="completed",
        project_id=project_id,
        completion_date_filter=completion_filter,
    )

    try:
        filterer = TaskFilterer()
        all_completed = await filterer.filter(
            property_filter=property_filter,
            sort_by_priority=False,
            tz_info=tz,
        )
    except Exception as e:
        logging.error(
            "Failed to fetch completions for project %s: %s",
            project_id,
            e,
            exc_info=True,
        )
        return format_response({"error": str(e), "status": "error"})

    already_processed = get_processed_ids_for_project(project_id)
    unprocessed = [t for t in all_completed if t.get("id") not in already_processed]

    logging.info(
        "project %s: %d completed in last %d days, %d unprocessed",
        project_id,
        len(all_completed),
        days,
        len(unprocessed),
    )
    return format_response(
        [{k: v for k, v in t.items() if v and k not in SYNC_FIELDS} for t in unprocessed]
    )


@mcp.tool(structured_output=False)
@require_ticktick_client
async def ticktick_mark_completion_processed(
    task_id: str,
    project_id: str,
    title: Optional[str] = None,
    completed_time: Optional[str] = None,
    notes: Optional[str] = None,
) -> str:
    """Record that a completed task has been dealt with.

    Call it once for each task from ``ticktick_get_unprocessed_completions``,
    after handling it. The task then stops appearing there.

    Args:
        task_id (str): The task's full ID.
        project_id (str): ID or name of the project the task is in.
        title (str, optional): Task title, kept with the record.
        completed_time (str, optional): The task's ``completedTime``.
        notes (str, optional): How the completion was handled.

    Returns:
        ``{"status": "ok", "task_id": "..."}``, or ``"already_processed"``
        if it was already recorded.
        ``{"error": "...", "status": "error"}`` on failure.
    """
    init_db()
    project_id, error = _resolve_completion_project(project_id)
    if error is not None:
        return error

    if is_processed(task_id):
        return format_response({"status": "already_processed", "task_id": task_id})

    try:
        mark_processed(
            task_id=task_id,
            project_id=project_id,
            title=title,
            completed_time=completed_time,
            notes=notes,
        )
        return format_response({"status": "ok", "task_id": task_id})
    except Exception as e:
        logging.error("Failed to mark task %s as processed: %s", task_id, e, exc_info=True)
        return format_response({"error": str(e), "status": "error"})
