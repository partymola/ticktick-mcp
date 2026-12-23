"""MCP tools for creating, reading, updating, deleting, and reorganising tasks.

This module sits between the agent-facing MCP layer and ``ticktick-py``'s
``TaskManager``. It addresses three problems the underlying library does
not handle on its own:

* ``builder()`` silently drops date/reminder/priority/timezone fields in
  some situations -- we re-populate the task dict after calling it.
* ``update()`` posts whatever it is given -- we fetch the existing task,
  then overlay only the fields the caller actually set
  (``exclude_unset=True``), so the POST carries the other editable fields too.
* The API echoes a sparse response -- we compare it against what we
  sent (``verify_mutation``) and surface ``_verification_warnings``
  alongside the data.

Day-of-week validation is enforced on create/update: callers must supply
``expectedDayOfWeek`` whenever they set ``dueDate`` to a new date, and a
mismatch raises before any API call.
"""

import datetime
import logging
import os
import re
from typing import Any, List, Optional, Union
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, field_serializer, model_validator
from pydantic.alias_generators import to_snake
from ticktick.exceptions import WriteItemsFailed
from ticktick.helpers.time_methods import convert_date_to_tick_tick_format
from tzlocal import get_localzone

from ..client import TickTickClientSingleton
from ..compact import CONTENT_PREVIEW_CHARS, DETAIL_COMPACT, normalise_detail, render_task_list
from ..completion_db import (
    clear_processed,
    get_processed_ids_for_project,
    init_db,
    is_processed,
    mark_processed,
)
from ..freshness import ensure_fresh, last_error, stale_note, when_to_retry
from ..helpers import (
    ToolLogicError,
    format_response,
    require_ticktick_client,
)
from ..mcp_instance import mcp
from ..projects import confirmed_project, is_known_project_id
from ..projects import resolve_project_id as _resolve_project_id
from ..verification import instant, verify_dates, verify_mutation
from ..writes import NOT_READ_BACK, WriteFailed, refused_item, send

logger = logging.getLogger(__name__)


# --- Constants ---

UPDATABLE_FIELDS: set[str] = {
    "id",
    "projectId",
    "title",
    "content",
    "desc",
    "startDate",
    "dueDate",
    "timeZone",
    "isAllDay",
    "reminders",
    "repeatFlag",
    "priority",
    "sortOrder",
    "items",
    "status",
    "tags",
}

_V2_OMITTED_FIELDS: frozenset[str] = frozenset(
    {"etag", "modifiedTime", "createdTime", "creator", "deleted"}
)

# What a task carries when a caller hands a fetched one back: TickTick's own
# fields that the main update leaves alone, then the keys these tools add.
_READ_ONLY_FIELDS: frozenset[str] = frozenset(
    {
        "assignee",
        "attachments",
        "childIds",
        "columnId",
        "commentCount",
        "completedTime",
        "completedUserId",
        "deleted",
        "exDate",
        "focusSummaries",
        "imgMode",
        "isFloating",
        "kind",
        "parentId",
        "pinnedTime",
        "pomodoroSummaries",
        "progress",
        "reminder",
        "repeatFirstDate",
        "repeatFrom",
        "repeatTaskId",
    }
)
_BOOKKEEPING_FIELDS: frozenset[str] = (_V2_OMITTED_FIELDS - {"deleted"}) | {
    "etimestamp",
    "contentPreview",
    "outcome",
    "completion_recorded",
    "next_occurrence_id",
    "_stale_note",
    "_verification_warnings",
}

_DAY_NAMES: list[str] = [
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
    "Sunday",
]
_DAY_NAMES_LOWER: set[str] = {d.lower() for d in _DAY_NAMES}


# --- Models ---


class SubtaskItem(BaseModel):
    """One entry in a task's checklist (``items``)."""

    model_config = ConfigDict(populate_by_name=True, extra="allow")

    title: Optional[str] = None
    status: Optional[int] = None


_EXCLUDE_SENTINEL = object()


class TaskObject(BaseModel):
    """Pydantic model used for ``ticktick_update_task`` input.

    Keys may be camelCase or snake_case, ``ticktick_create_task``'s names
    included. ``expectedDayOfWeek`` is validation-only -- it never appears in
    the serialised output sent to the API.
    """

    # "allow" keeps an unknown key for update_task to refuse by name.
    model_config = ConfigDict(extra="allow")

    id: Optional[str] = None
    # Accepts a project name as well as an id; see AGENTS.md "Project resolution".
    projectId: Optional[str] = None
    title: Optional[str] = None
    content: Optional[str] = None
    desc: Optional[str] = None
    startDate: Optional[Union[str, datetime.datetime]] = None
    dueDate: Optional[Union[str, datetime.datetime]] = None
    timeZone: Optional[str] = None
    isAllDay: Optional[bool] = None
    reminders: Optional[List[Any]] = None
    repeatFlag: Optional[str] = None
    priority: Optional[int] = 0
    sortOrder: Optional[int] = None
    items: Optional[List[SubtaskItem]] = None
    status: Optional[int] = None
    tags: Optional[List[str]] = None

    # Validation-only field, stripped on dump.
    expectedDayOfWeek: Optional[str] = None

    @model_validator(mode="before")
    @classmethod
    def _accept_other_names(cls, data: Any) -> Any:
        """Rename snake_case keys and create_task's names. One whose field is
        already given keeps its name, so it is refused as unknown rather than
        either value winning."""
        if not isinstance(data, dict):
            return data
        names = {to_snake(field): field for field in cls.model_fields} | {
            "all_day": "isAllDay",
            "allDay": "isAllDay",
            "repeat": "repeatFlag",
        }
        renamed: dict = {}
        for key, value in data.items():
            field = names.get(key, key)
            renamed[key if field in data or field in renamed else field] = value
        if renamed.get("projectId", "") is None:  # no task is without a project
            del renamed["projectId"]
        return renamed

    @field_serializer("startDate")
    def _serialize_start_date(self, value, _info):
        return _serialize_date_field(value, self.timeZone)

    @field_serializer("dueDate")
    def _serialize_due_date(self, value, _info):
        return _serialize_date_field(value, self.timeZone)

    def model_dump(self, **kwargs):  # type: ignore[override]
        # Always exclude expectedDayOfWeek - it is a validation-only field.
        exclude = kwargs.pop("exclude", None) or set()
        if isinstance(exclude, set):
            exclude = exclude | {"expectedDayOfWeek"}
        elif isinstance(exclude, dict):
            exclude = {**exclude, "expectedDayOfWeek": True}
        else:
            exclude = set(exclude) | {"expectedDayOfWeek"}
        return super().model_dump(exclude=exclude, **kwargs)

    def update(self, src: dict) -> None:
        """Overlay non-None values from ``src`` onto this model's fields."""
        for key, value in src.items():
            if value is None:
                continue
            if key in self.model_fields:
                object.__setattr__(self, key, value)


# TickTick parses these in a title rather than showing them: '#tag' creates the
# tag on the account, '@' assigns, '~' sets a duration. Each binds to what
# follows it, so a bare '#' or a trailing '@' is ordinary prose and must not warn.
TITLE_MARKERS = (
    (re.compile(r"#\w"), "#", "creates a tag on your account"),
    (re.compile(r"@\w"), "@", "is read as an assignee"),
    (re.compile(r"~\d"), "~", "is read as a duration"),
)


def _title_marker_warning(title: str) -> Optional[str]:
    found = [(ch, effect) for rx, ch, effect in TITLE_MARKERS if rx.search(title or "")]
    if not found:
        return None
    parts = ", ".join(f"{ch!r} {effect}" for ch, effect in found)
    return (
        f"Title contains characters parsed by TickTick as markers rather than text: "
        f"{parts}. The title will not read back as written."
    )


PROTECTED_TASK_IDS_ENV = "TICKTICK_MCP_PROTECTED_TASK_IDS"
_PLAIN_ID = re.compile(r"[A-Za-z0-9]+")


def _norm_task_id(value: Any) -> str:
    """Normalise an id for comparison.

    Config and caller ids must go through the same funnel: normalising only the
    configured side lets a padded or recased id slip past the check and reach
    the API, which resolves it anyway.
    """
    if not isinstance(value, str):
        return ""
    return value.strip().strip("\"'").casefold()


def _load_protected_task_ids() -> frozenset:
    raw = os.environ.get(PROTECTED_TASK_IDS_ENV, "")
    ids = frozenset(_norm_task_id(part) for part in raw.replace(",", " ").split())
    return ids - {""}


PROTECTED_TASK_IDS: frozenset = _load_protected_task_ids()

if PROTECTED_TASK_IDS:
    # Count only - the ids themselves are account data.
    logger.info("Protected task ids loaded: %d", len(PROTECTED_TASK_IDS))


def _protected_refusal(ids) -> Optional[str]:
    """Return a refusal payload if any of ``ids`` names a protected task, or is
    not a plain id. The second applies whether or not anything is protected.

    Runs before anything that reads or writes the task. A batch containing one
    refused id is refused whole, because a partial delete cannot be undone.
    """
    hits = sorted({_norm_task_id(i) for i in ids} & PROTECTED_TASK_IDS)
    if hits:
        return _refusal_payload(hits, "named directly")

    # An id goes into the request path, where "x/../<id>" becomes "<id>".
    odd = [i for i in ids if isinstance(i, str) and i and not _PLAIN_ID.fullmatch(i)]
    if odd:
        return format_response(
            {
                "error": (
                    f"Not a task id: {', '.join(repr(i) for i in odd)}. A task id holds only "
                    "letters and digits. Nothing was changed."
                ),
                "status": "error",
            }
        )
    return None


def _unread_refusal(client) -> Optional[str]:
    """Sync, and refuse the change if that failed.

    Everything a change sends is read from local state: the body of an update,
    the list a task moves out of, the subtasks a protected task may be among.
    """
    if ensure_fresh(client, force=True):
        return None
    return _not_sent("A change is built on a fresh copy of your tasks, and that")


def _not_sent(needed: str) -> str:
    return format_response(
        {
            "outcome": "not_sent",
            "status": "error",
            "error": (
                f"Nothing was sent to TickTick. {needed} could not be read ({last_error()}). "
                f"{when_to_retry()} If it keeps failing, restart the server, or run "
                "`ticktick-mcp auth` in a terminal to see what is wrong."
            ),
        }
    )


def _protected_relation_refusal(client, ids, own_parent: bool = True) -> Optional[str]:
    """Refuse when ``ids`` are unprotected but a protected task hangs off them.

    TickTick propagates delete/move through subtasks and lets a reparent
    restructure a task nobody named, so an id check alone leaves a protected
    task reachable via its parent. ``own_parent=False`` checks only what is
    beneath the named task, for a change that leaves its parent as it is.

    Reads the parent/child links out of local state, so call it only after
    ``_unread_refusal`` let the change through.
    """
    if not PROTECTED_TASK_IDS or client is None:
        return None
    if not isinstance(getattr(client, "state", None), dict):
        # Relations live in this mapping, so without it there is nothing to
        # rule a protected subtask out with, and a delete cannot be undone.
        return format_response(
            {
                "outcome": "protection_unverifiable",
                "error": (
                    "Refused: local state is not readable, so a protected task hanging off "
                    "this one could not be ruled out. Retrying will not help: the client is "
                    "not holding usable state."
                ),
            }
        )
    related = set()
    for task_id in ids:
        if not isinstance(task_id, str):
            continue
        related |= {_norm_task_id(d) for d in _descendants(client, task_id)}
        if own_parent:  # restructured by a delete, a move and a reparent
            related.add(_norm_task_id(_lookup(client, task_id).get("parentId")))
    hits = related & PROTECTED_TASK_IDS
    if not hits:
        return None
    return _refusal_payload(sorted(hits), "a parent or descendant of the task you named")


def _lookup(client, task_id: str) -> dict:
    """The task in local state, or ``{}``. A lookup that raises must not end a
    walk early, which would open the guard to the rest of the batch."""
    try:
        task = client.get_by_id(task_id)
    except Exception:
        return {}
    return task if isinstance(task, dict) else {}


def _descendants(client, task_id: str) -> list[str]:
    """Every id beneath ``task_id`` in local state, each once.

    Reads ``parentId`` as well as ``childIds``: a task can record its parent
    without the parent listing it.
    """
    state = getattr(client, "state", None)
    children: dict = {}
    for task in (state.get("tasks") or []) if isinstance(state, dict) else []:
        if not isinstance(task, dict) or not isinstance(task.get("id"), str):
            continue
        # Keyed on the normalised parent id, which is "" for anything that is
        # not a string. Storing those would put every orphan in one bucket and
        # hand the whole bucket to the next id that normalises to "".
        parent = _norm_task_id(task.get("parentId"))
        if parent:
            children.setdefault(parent, []).append(task["id"])

    found: list[str] = []
    seen = {_norm_task_id(task_id)}
    frontier = [task_id]
    while frontier:
        current = frontier.pop()
        listed = [c for c in _lookup(client, current).get("childIds") or [] if isinstance(c, str)]
        for child in children.get(_norm_task_id(current), []) + listed:
            if _norm_task_id(child) not in seen:
                seen.add(_norm_task_id(child))
                found.append(child)
                frontier.append(child)
    return found


def _refusal_payload(hits: list, relation: str) -> str:
    return format_response(
        {
            "outcome": "protected_task",
            "protected_task_ids": hits,
            "error": (
                f"Refused: {', '.join(hits)} is {relation} and is listed in "
                f"{PROTECTED_TASK_IDS_ENV}, which marks tasks that must never be "
                "modified. Nothing was changed. Remove the id from "
                f"{PROTECTED_TASK_IDS_ENV} if this was intended."
            ),
        }
    )


def _serialize_date_field(value: Any, tz: Optional[str]) -> Any:
    """Serialise a date field for the API."""
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, datetime.datetime):
        tz_name = tz or _local_tz_name()
        return convert_date_to_tick_tick_format(value, tz_name)
    return value


def _local_tz_name() -> str:
    """Return the system's IANA timezone name."""
    local = get_localzone()
    return getattr(local, "key", None) or str(local)


def _date_zone(client, *given: Any) -> str:
    """The zone a date without an offset is read in: the first of ``given``
    that is set, then the account's, then the host's."""
    zones = (*given, getattr(client, "time_zone", None))
    return next((zone for zone in zones if zone), None) or _local_tz_name()


def _to_ticktick_date(value: datetime.datetime, zone: str, field_name: str) -> str:
    """``value`` as TickTick takes a date, one without an offset read in ``zone``."""
    try:
        return convert_date_to_tick_tick_format(value, zone)
    except KeyError as exc:  # pytz's error for a name it does not have
        raise ToolLogicError(
            f"{field_name} has no offset, and the time zone it would be read in, {zone!r}, is "
            "not a known one. Give the date an offset such as +01:00, or set a valid IANA "
            "time zone. Nothing was changed."
        ) from exc


# --- Day-of-week validation ---


def _validate_day_of_week(
    date_value: Any,
    expected_day: str,
    field_name: str,
    time_zone: Optional[str] = None,
) -> None:
    """Raise ``ToolLogicError`` if ``date_value`` does not fall on ``expected_day``.

    ``expected_day`` must be an English weekday name (Monday..Sunday).
    Non-English names are rejected with a clear error message.

    If ``date_value`` is ``None`` we no-op.
    """
    if date_value is None:
        return

    if not isinstance(expected_day, str):
        raise ToolLogicError(f"Invalid expectedDayOfWeek for {field_name}: must be a string")

    normalised = expected_day.strip()
    if normalised.lower() not in _DAY_NAMES_LOWER:
        raise ToolLogicError(
            f"Invalid expectedDayOfWeek for {field_name}: {expected_day!r}. "
            "Must be an English weekday name (Monday..Sunday)."
        )

    if isinstance(date_value, datetime.datetime):
        dt = date_value
    elif isinstance(date_value, str):
        cleaned = date_value.replace("Z", "+00:00") if date_value.endswith("Z") else date_value
        try:
            dt = datetime.datetime.fromisoformat(cleaned)
        except ValueError as exc:
            raise ToolLogicError(f"Cannot parse {field_name} for day-of-week check: {exc}") from exc
    else:
        raise ToolLogicError(
            f"Cannot interpret {field_name} value of type {type(date_value).__name__}"
        )

    tz_obj: Optional[ZoneInfo] = None
    if time_zone:
        try:
            tz_obj = ZoneInfo(time_zone)
        except ZoneInfoNotFoundError:
            tz_obj = None

    if tz_obj is not None and dt.tzinfo is not None:
        dt = dt.astimezone(tz_obj)

    actual = _DAY_NAMES[dt.weekday()]
    expected_canonical = next(d for d in _DAY_NAMES if d.lower() == normalised.lower())

    if actual.lower() != normalised.lower():
        tz_clause = f" in {time_zone}" if tz_obj is not None else ""
        raise ToolLogicError(
            f"{field_name} falls on {actual}{tz_clause}, not {expected_canonical}."
        )


def _parse_iso_to_datetime(value: str, field_name: str) -> datetime.datetime:
    """Parse an ISO datetime string, raising ValueError on bad input."""
    cleaned = value.replace("Z", "+00:00") if value.endswith("Z") else value
    try:
        return datetime.datetime.fromisoformat(cleaned)
    except ValueError as exc:
        raise ValueError(f"Invalid date format for {field_name}: {value!r}") from exc


def _with_offset(value: Any, zone: str, field_name: str) -> Any:
    """``value`` as it is if it says its offset or is empty, else read in ``zone``."""
    if not value:
        return value
    is_date = isinstance(value, datetime.datetime)
    parsed = value if is_date else _parse_iso_to_datetime(value, field_name)
    return value if parsed.tzinfo else _to_ticktick_date(parsed, zone, field_name)


def _normalise_reminder(reminder: Any) -> Optional[str]:
    """Reduce a reminder of either form to its trigger string."""
    if isinstance(reminder, str):
        return reminder
    if isinstance(reminder, dict):
        return reminder.get("trigger")
    return None


def _check_reminders(reminders: Optional[list]) -> None:
    """Raise ``ToolLogicError`` for a reminder that says no time to fire."""
    for reminder in reminders or []:
        trigger = _normalise_reminder(reminder)
        if not isinstance(trigger, str) or not trigger.strip():
            raise ToolLogicError(
                f"Reminder {reminder!r} has no trigger. Pass a trigger string such as "
                "'TRIGGER:-PT30M', or an object with one under 'trigger'."
            )


def _record_completion(task_id: str, task: dict, completed_time: Optional[str]) -> bool:
    """Record a completion made here, keyed on the task's own ``projectId``."""
    try:
        init_db()
        mark_processed(
            task_id=task_id,
            project_id=task["projectId"],
            title=task.get("title"),
            completed_time=completed_time,
            notes="completed via ticktick_complete_task",
        )
        # Read the store back rather than inferring success from the absence of
        # an exception: mark_processed swallows every IntegrityError as a
        # duplicate, so a row it never wrote would otherwise report as written.
        # Asked per project, which is the question the queue asks: a row left
        # under a project the task has since moved out of suppresses nothing.
        return task_id in get_processed_ids_for_project(task["projectId"])
    except Exception as exc:
        logger.error("Could not record completion of %s: %s", task_id, exc, exc_info=True)
        return False


def _forget_completion(task_id: str) -> bool:
    """Drop any completion record for ``task_id``, so a later one is news again."""
    try:
        init_db()
        clear_processed(task_id)
        return not is_processed(task_id)
    except Exception as exc:
        logger.error(
            "Could not clear the completion record for %s: %s", task_id, exc, exc_info=True
        )
        return False


def _shows(task: dict, field: str, asked: Any) -> bool:
    """True if ``task``, as read back, holds what the caller asked for."""
    held = task.get(field)
    if field == "reminders" and not asked:
        return True  # null asks for nothing, and _clear_reminders judges []
    if not asked or not held:
        return not asked and not held
    if field in ("startDate", "dueDate"):
        return instant(asked) == instant(held)
    if field == "reminders":
        return {_normalise_reminder(r) for r in asked} == {_normalise_reminder(r) for r in held}
    if field == "tags":  # stored in lowercase
        return {t.casefold() for t in asked} == {t.casefold() for t in held}
    if field == "items":  # stored with fields of their own
        return len(asked) == len(held) and all(
            entry.items() <= kept.items() for entry, kept in zip(asked, held)
        )
    return held == asked


def _clear_reminders(client, explicit: dict, landed: dict) -> tuple[dict, list[str]]:
    """Remove reminders the open API kept when the caller emptied them.

    Returns ``landed`` as it now stands, and any warning. The open API ignores
    an empty list, so this uses the v2 batch route, which honours one only with
    an empty singular ``reminder`` beside it. That route loses the dates from a
    sparse body and overwrites without a conflict check, so it gets the whole
    task as just read, or nothing.
    """
    if explicit.get("reminders") != []:
        return landed, []
    task_id = explicit["id"]
    try:
        stored = client.get_by_id(task_id)
        if not (stored or landed).get("reminders"):
            return {**landed, "reminders": []}, []
        # A read not yet showing the caller's own change would undo it.
        in_step = all(
            stored.get(field) == explicit[field]
            for field in explicit.keys() & {"title", "content", "desc", "priority"}
            if explicit[field] is not None
        )
        if stored and in_step:
            body = {k: v for k, v in stored.items() if k not in _V2_OMITTED_FIELDS}
            body.update(reminders=[], reminder="")
            client.http_post(
                f"{client.BASE_URL}batch/task",
                json={"add": [], "update": [body], "delete": []},
                cookies=client.cookies,
                headers=client.HEADERS,
            )
            # The read-back decides: the route answers 200 to a clear that did not take.
            fresh = client.get_by_id(task_id) if ensure_fresh(client, force=True) else None
            if fresh and not fresh.get("reminders"):
                return {**landed, "reminders": []}, []
    except Exception as exc:
        logger.error("Could not clear the reminders of %s: %s", task_id, exc, exc_info=True)
    return landed, [
        "reminders: sent empty but could not be confirmed as cleared. "
        "Check the task in the TickTick app."
    ]


def _is_recurring(task: dict) -> bool:
    """True if ``task`` carries recurrence metadata.

    Not keyed on ``repeatFlag`` alone: a live recurring task can have an empty
    one while still carrying ``repeatFrom`` / ``repeatTaskId``.
    ``repeatFrom`` is a mode field (``"0"`` = from due date, ``"2"`` = from
    completion date), so its mere presence signals recurrence.
    ``repeatFirstDate`` alone does not count: it says when a series began.
    """
    if not isinstance(task, dict):
        return False
    if task.get("repeatTaskId"):
        return True
    if task.get("repeatFrom") not in (None, "", "0"):
        return True
    repeat_flag = task.get("repeatFlag")
    return bool(repeat_flag and str(repeat_flag).strip())


# --- create_task ---


@mcp.tool(structured_output=False)
@require_ticktick_client
async def ticktick_create_task(
    title: str,
    project_id: Optional[str] = None,
    content: Optional[str] = None,
    desc: Optional[str] = None,
    all_day: Optional[bool] = None,
    start_date: Optional[str] = None,
    due_date: Optional[str] = None,
    expected_day_of_week: Optional[str] = None,
    time_zone: Optional[str] = None,
    reminders: Optional[List[str]] = None,
    repeat: Optional[str] = None,
    priority: Optional[int] = None,
    sort_order: Optional[int] = None,
    items: Optional[List[dict]] = None,
) -> str:
    """Create a new task.

    Args:
        title (str): Task title. Required.
        project_id (str, optional): Project ID or name. Defaults to inbox.
            Accepts the project's name as well as its ID
            (case-insensitive, trimmed; "Inbox" resolves to the inbox).
            Two projects sharing a name is an error, not a guess.
        content (str, optional): Long-form content (markdown supported).
        desc (str, optional): Short description / checklist subtitle.
        all_day (bool, optional): True for all-day tasks.
        start_date (str, optional): ISO 8601 start datetime, e.g.
            ``"2026-04-13T09:00:00+01:00"``. TickTick keeps only one date for
            a task made here, so a start that differs from ``due_date`` is
            lost, and ``_verification_warnings`` says so. A task that runs
            from one day or time to another has to be set in the TickTick
            app.
        due_date (str, optional): ISO 8601 due datetime.
        expected_day_of_week (str, optional): English weekday name. Required
            when ``due_date`` is set; mismatch returns an error.
        time_zone (str, optional): IANA timezone. A date without an offset
            is read in it, or in the TickTick account's own zone if unset.
        reminders (list[str], optional): TickTick trigger strings, e.g.
            ``["TRIGGER:-PT30M"]``.
        repeat (str, optional): Recurrence rule (RFC 5545), with its
            ``RRULE:`` prefix, e.g. ``"RRULE:FREQ=WEEKLY;BYDAY=MO"``.
        priority (int, optional): 0=None, 1=Low, 3=Medium, 5=High.
        sort_order (int, optional): Position within project.
        items (list[dict], optional): Subtask items.

    Returns:
        JSON object containing the created task. ``_verification_warnings``
        carries everything worth knowing about what landed: a response that
        did not match what was sent, a due date that is missing and so will
        fire no reminder at all or all-day and so no timed one, a title
        character TickTick parses as a marker, and content longer than the
        compact preview.
        On failure: ``{"error": "...", "status": "error"}``. A call to
        TickTick that failed adds ``outcome``: ``not_sent`` (safe to try
        again), ``refused`` (nothing changed) or ``unknown`` (the task may
        exist, so look for it before creating it again).

    Limitations:
        - ``builder()`` in ``ticktick-py`` sometimes omits dates,
          reminders, priority and timezone; we re-populate them after
          the call.

    Agent Usage Guide:
        - Always pair ``due_date`` with ``expected_day_of_week``.
        - Pass a project name directly, or list ids with
          ticktick_get_all(search="projects").

    Example:
        ticktick_create_task(
            title="Replace kitchen tap washer",
            project_id="<your-project-id>",
            due_date="2026-06-01T20:45:00+01:00",
            expected_day_of_week="Monday",
            time_zone="Europe/London",
            priority=3,
        )
    """
    client = TickTickClientSingleton.get_client()

    try:
        project_id = _resolve_project_id(client, project_id)
        # The resolver passes on what it cannot place. After a failed sync that
        # may be a name, which TickTick would take for an id.
        if (
            project_id is not None
            and not is_known_project_id(client, project_id)
            and not ensure_fresh(client)
        ):
            return _not_sent(f"The project list, needed to find {project_id!r},")

        # --- Date parsing first, so bad input surfaces with a clear error. ---
        time_zone = time_zone or None
        zone = _date_zone(client, time_zone)
        start_dt: Optional[datetime.datetime] = None
        due_dt: Optional[datetime.datetime] = None
        dates: dict[str, str] = {}
        if start_date is not None:
            start_dt = _parse_iso_to_datetime(start_date, "start_date")
            dates["startDate"] = _to_ticktick_date(start_dt, zone, "start_date")
        if due_date is not None:
            due_dt = _parse_iso_to_datetime(due_date, "due_date")
            dates["dueDate"] = _to_ticktick_date(due_dt, zone, "due_date")

        # --- Day-of-week validation (before any network I/O) ---
        if due_date is not None:
            if expected_day_of_week is None:
                return format_response(
                    {
                        "error": (
                            "due_date set but expected_day_of_week is missing. "
                            "Supply the English day name to confirm the date."
                        ),
                        "status": "error",
                    }
                )
            _validate_day_of_week(due_date, expected_day_of_week, "due_date", time_zone)

        # --- Build task dict via the library. ticktick-py expects the
        # TickTick API field names (camelCase), so translate here. ---
        builder_kwargs: dict[str, Any] = {"title": title}
        if project_id is not None:
            builder_kwargs["projectId"] = project_id
        if content is not None:
            builder_kwargs["content"] = content
        if desc is not None:
            builder_kwargs["desc"] = desc
        if all_day is not None:
            builder_kwargs["allDay"] = all_day
        if start_dt is not None:
            builder_kwargs["startDate"] = start_dt
        if due_dt is not None:
            builder_kwargs["dueDate"] = due_dt
        if time_zone is not None:
            builder_kwargs["timeZone"] = time_zone
        if reminders is not None:
            builder_kwargs["reminders"] = reminders
        if repeat is not None:
            builder_kwargs["repeat"] = repeat
        if priority is not None:
            builder_kwargs["priority"] = priority
        if sort_order is not None:
            builder_kwargs["sortOrder"] = sort_order
        if items is not None:
            builder_kwargs["items"] = items

        task_dict = client.task.builder(**builder_kwargs)

        # The names a task holds these under, not the builder's.
        for name, field in (("allDay", "isAllDay"), ("repeat", "repeatFlag")):
            if name in task_dict:
                task_dict[field] = task_dict.pop(name)

        # The builder moves a due date to the next day when both are midnight.
        task_dict.update(dates)

        # --- Re-populate fields the builder may have dropped ---
        if reminders is not None and "reminders" not in task_dict:
            task_dict["reminders"] = reminders
        if priority is not None and "priority" not in task_dict:
            task_dict["priority"] = priority
        if time_zone is not None and "timeZone" not in task_dict:
            task_dict["timeZone"] = time_zone

        created, synced = send(
            client.task.create,
            task_dict,
            check="A second call makes a second task, so look for this one with "
            "ticktick_filter_tasks",
        )

        warnings = [] if synced else [NOT_READ_BACK]
        warnings += verify_mutation("create", task_dict, created or {})
        warnings += verify_dates(task_dict, created or {})
        # Read all-day off what was built and created, not off the request:
        # ticktick-py infers it when start and due are both exact midnight, so
        # a caller who never passed all_day can still get an all-day task, and
        # that is the case they cannot already know about.
        landed_all_day = bool(
            all_day
            or task_dict.get("isAllDay")
            or (isinstance(created, dict) and (created.get("isAllDay") or created.get("allDay")))
        )
        if due_date is None:
            warnings.append("No due_date set: TickTick will not trigger reminders for this task.")
        elif landed_all_day:
            warnings.append(
                "Task is all-day: TickTick will not trigger a timed reminder for it. "
                "Set a due_date with a time instead if you want one."
            )

        marker_warning = _title_marker_warning(title)
        if marker_warning:
            warnings.append(marker_warning)

        if content and len(content) > CONTENT_PREVIEW_CHARS:
            warnings.append(
                f"Content is longer than the {CONTENT_PREVIEW_CHARS}-char compact preview. "
                "List tools return compact output by default, so the remainder will not "
                "appear there or match a keyword search against it - keep the searchable "
                "part first, or park the detail elsewhere and reference it."
            )

        result = dict(created) if isinstance(created, dict) else {"result": created}
        if warnings:
            result["_verification_warnings"] = warnings

        return format_response(result)

    except WriteFailed as exc:
        return format_response(exc.reply)
    except ToolLogicError as exc:
        return format_response({"error": str(exc), "status": "error"})
    except ValueError as exc:
        return format_response({"error": str(exc), "status": "error"})
    except Exception as exc:
        logger.error("ticktick_create_task failed: %s", exc, exc_info=True)
        return format_response({"error": str(exc), "status": "error"})


# --- update_task ---


@mcp.tool(name="ticktick_update_task", structured_output=False)
@require_ticktick_client
async def update_task(task_object: TaskObject) -> str:
    """Update an existing task without wiping unmodified fields.

    Send only the fields to change. The tool fetches the current task and
    overlays ONLY the fields the caller explicitly set
    (``exclude_unset=True``), sending the other editable fields back with them.

    Args:
        task_object (TaskObject): Must include ``id``. All other fields
            are optional; set only the ones you want to change. When
            ``dueDate`` is set you must also set ``expectedDayOfWeek``,
            unless it is the date the task already has. A date without an
            offset is read in ``timeZone`` if you send one, else in the
            task's own zone, else in the TickTick account's. A task that is
            not among your open ones cannot be looked up, and
            ``_verification_warnings`` then names the zone used.
            Names may be camelCase or snake_case (``dueDate`` or
            ``due_date``). A name that is not a task field is an error, and
            nothing is changed. ``projectId`` takes a project's ID or name;
            one the account does not have is an error too.

    Returns:
        JSON object containing the updated task.
        ``_verification_warnings`` is attached when the response did not
        match what we sent, when a ``reminders: []`` removal could not be
        confirmed, and when ``status: 0`` was set but the local completion
        record could not be cleared. That last one says nothing about whether
        the update itself landed.
        ``outcome`` is added when TickTick answered with nothing and the
        task was read back instead. ``updated``: it holds every value sent.
        ``no_op``: it did not change, so the update did not apply.
        ``unconfirmed``: some values sent are not in it, or it could not be
        read back at all. ``_verification_warnings`` says which; look at the
        task before sending them again.
        On failure: ``{"error": "...", "status": "error"}``. With
        ``outcome: "project_list_unverifiable"`` the project list could not
        be refreshed to confirm ``projectId``, so retry rather than
        concluding the project is gone. ``not_sent``: nothing was
        sent, so it is safe to try again. ``refused``: nothing changed.
        ``unknown``: the update may have been made, so check first.

    Limitations:
        - TickTick keeps only one date for a task whose dates are changed
          here. A task that runs from one day or time to another, set in the
          TickTick app, keeps both while you leave its dates alone. Changing
          either one leaves it with the due date only, and
          ``_verification_warnings`` names the start that was lost. Removing
          the due date (``null``) removes the start as well.
        - A fetched task may be sent back whole. A completed one with a due
          date still needs ``expectedDayOfWeek``. The fields this tool cannot
          set (``etag``, ``kind``, ``parentId``, ``columnId`` and the like)
          are left as they are, and ``_verification_warnings`` names one
          sent with a different value. Nest a task with
          ``ticktick_make_subtask``.
        - Setting ``status: 0`` also clears any local record of this task's
          earlier completion, so a later completion is surfaced by
          ``ticktick_get_unprocessed_completions`` again. A clear that fails
          is reported in ``_verification_warnings``.
        - ``reminders: []`` removes whatever reminders the task has at that
          moment, so do not send it back from an old copy of the task.
          ``_verification_warnings`` says so if the removal could not be
          confirmed. ``reminders: null`` leaves them alone. A non-empty list
          replaces them; each entry is a trigger string such as
          ``"TRIGGER:-PT30M"``, or an object with one under ``trigger``. An
          entry without a trigger is an error. Sending ``dueDate`` and
          ``startDate`` as ``null`` removes the date, and its reminders with
          it.

    Agent Usage Guide:
        - To reschedule a task, send a single update with the new
          ``dueDate`` + ``expectedDayOfWeek``. Do NOT complete and
          recreate.

    Example:
        ticktick_update_task(task_object={
            "id": "60ca9dbc8f08516d9dd56324",
            "projectId": "<your-project-id>",
            "priority": 5,
            "dueDate": "2026-06-15T20:45:00+01:00",
            "expectedDayOfWeek": "Monday",
            "timeZone": "Europe/London",
        })
    """
    # Callers may pass a raw dict; the guard runs before that is normalised
    # below, so read the id from either shape rather than bypassing on dicts.
    refusal = _protected_refusal(
        (task_object.get("id") if isinstance(task_object, dict) else task_object.id,)
    )
    if refusal is not None:
        return refusal

    try:
        if isinstance(task_object, dict):
            task_object = TaskObject(**task_object)

        if not task_object.id:
            return format_response({"error": "task_object.id is required", "status": "error"})

        _check_reminders(task_object.reminders)

        client = TickTickClientSingleton.get_client()

        # Day-of-week validation before any I/O.
        if task_object.dueDate is not None and task_object.expectedDayOfWeek:
            _validate_day_of_week(
                task_object.dueDate,
                task_object.expectedDayOfWeek,
                "dueDate",
                task_object.timeZone,
            )

        # Sync before reading the task we are about to overlay-and-POST: an
        # update built on a stale snapshot can re-POST stale fields.
        refusal = _unread_refusal(client)
        if refusal is not None:
            return refusal

        existing = client.get_by_id(task_object.id)
        if not isinstance(existing, dict):
            return format_response(
                {"error": f"Task not found: {task_object.id}", "status": "error"}
            )

        # TickTick would store a date without an offset as UTC.
        zone = _date_zone(client, task_object.timeZone, existing.get("timeZone"))
        guessed = []
        for field in ("startDate", "dueDate"):
            written = getattr(task_object, field)
            read = _with_offset(written, zone, field)
            if read != written:
                setattr(task_object, field, read)
                if not existing and not task_object.timeZone:
                    guessed.append(
                        f"{field}: read in {zone}, because the task's own time zone could not "
                        "be looked up. Send it with an offset or timeZone if that is wrong."
                    )

        # The date the task already has is not one the caller worked out.
        if task_object.dueDate is not None and not task_object.expectedDayOfWeek:
            due = instant(task_object.dueDate)
            if due is None or due != instant(existing.get("dueDate")):
                return format_response(
                    {
                        "error": (
                            "dueDate set but expectedDayOfWeek is missing. "
                            "Supply the English day name to confirm the date."
                        ),
                        "status": "error",
                    }
                )

        # The task's own project needs no confirming. Any other must be one the
        # account has: TickTick answers an update it cannot route with "".
        if task_object.projectId not in (None, existing.get("projectId")):
            task_object.projectId, refusal = confirmed_project(client, task_object.projectId)
            if refusal is not None:
                return refusal

        extra = task_object.model_extra or {}
        unknown = extra.keys() - _READ_ONLY_FIELDS - _BOOKKEEPING_FIELDS - existing.keys()
        if unknown:
            return format_response(
                {
                    "error": (
                        f"Unrecognised or repeated task fields: "
                        f"{', '.join(repr(k) for k in sorted(unknown))}. Nothing was changed. "
                        f"Fields that can be set: {', '.join(TaskObject.model_fields)}."
                    ),
                    "status": "error",
                }
            )
        warnings = guessed + [
            f"{key}: not changed, because this tool cannot set it"
            for key, value in extra.items()
            # A task not in the list has no value to compare, but these two ask
            # for something that did not happen.
            if (existing or key in ("deleted", "parentId"))
            and key not in _BOOKKEEPING_FIELDS
            and (value or None) != (existing.get(key) or None)
        ]

        # Completing, reopening or moving a task can take its subtasks along.
        # A whole task sent back names both fields and changes neither.
        if any(
            field in task_object.model_fields_set
            and getattr(task_object, field) != existing.get(field, unset)
            for field, unset in (("projectId", None), ("status", 0))
        ):
            refusal = _protected_relation_refusal(client, (task_object.id,), own_parent=False)
            if refusal is not None:
                return refusal

        # get_by_id returns {} (an empty dict -- still a dict, so it slips past
        # the guard above) for any id not in local sync state: typically a
        # completed recurring-history occurrence (its status-2 record is never
        # synced locally) or an unknown id. With no task to copy, the merged body
        # has no routable projectId, and the open-API update then silently no-ops
        # (returns ""). Name the one action that works: supply a projectId. When
        # the caller already set one, fall through: a routable body reopens the
        # occurrence cleanly.
        if not existing and not (
            "projectId" in task_object.model_fields_set and task_object.projectId
        ):
            return format_response(
                {
                    "outcome": "needs_project_id",
                    "status": "error",
                    "error": (
                        f"{task_object.id} is not in local sync state (typically a "
                        "completed recurring-history occurrence, or an unknown id), so "
                        "the update cannot be routed. Re-call ticktick_update_task with "
                        "projectId set on the task object to reopen/update it -- the id "
                        "alone is not enough."
                    ),
                }
            )

        # Reopening a completed recurring occurrence by its SERIES id is a silent
        # false-success: completing a recurring task rolls the SAME id forward
        # (status back to 0, dueDate advanced) and writes the completed instance to
        # a SEPARATE history record under a new id. So the series id is already
        # status 0 -- a status:0 "reopen" changes nothing and does NOT undo the
        # completion, yet the API echoes a normal task that reads as success.
        # Refuse with an explanation when the caller's ONLY substantive intent is
        # status:0 on an already-open recurring task. Any real edit (some field
        # other than status is set) falls through untouched, so a reschedule is
        # unaffected.
        substantive_fields = (task_object.model_fields_set & UPDATABLE_FIELDS) - {
            "id",
            "projectId",
            "status",
        }
        if (
            "status" in task_object.model_fields_set
            and task_object.status == 0
            and not substantive_fields
            and _is_recurring(existing)
            and existing.get("status", 0) == 0
        ):
            return format_response(
                {
                    "outcome": "reopen_no_effect",
                    "status": "error",
                    "error": (
                        "this is a recurring task already rolled forward to its next "
                        "occurrence (status 0), so a status:0 update changes nothing and "
                        "does NOT undo the prior completion -- the completed instance is a "
                        "separate history record under a different id. To revert the "
                        "completion, delete that history record and reset the dueDate; to "
                        "advance or skip the series, update dueDate instead."
                    ),
                }
            )

        if "status" in task_object.model_fields_set and task_object.status == 0:
            # Before the POST: a clear the update then fails to earn costs one
            # completion reappearing in the queue, where the other order loses a
            # note nobody reads.
            if not _forget_completion(task_object.id):
                warnings.append(
                    "the local record of this task's earlier completion could not be "
                    "cleared, so a later completion may not appear in "
                    "ticktick_get_unprocessed_completions"
                )

        merged: dict = {k: v for k, v in existing.items() if k in UPDATABLE_FIELDS}

        explicit = task_object.model_dump(mode="json", exclude_unset=True)
        for key, value in explicit.items():
            if key in UPDATABLE_FIELDS:
                merged[key] = value

        # Normalise reminders to list of trigger strings.
        if "reminders" in merged and isinstance(merged["reminders"], list):
            merged["reminders"] = [_normalise_reminder(r) for r in merged["reminders"]]
            merged["reminders"] = [r for r in merged["reminders"] if r is not None]

        look = (
            "Read the task with ticktick_get_by_id"
            if existing
            else "It was not among your open tasks, so look for it in the TickTick app"
        )
        own_start = existing.get("startDate") and (
            instant(existing["startDate"]) != instant(existing.get("dueDate"))
        )
        kept_start = instant(merged.get("startDate")) == instant(existing.get("startDate"))
        # TickTick removes the start with the due date, so ask for what will happen.
        if kept_start and existing.get("dueDate") and merged["dueDate"] is None:
            if own_start:
                warnings.append(
                    f"startDate: {existing['startDate']} goes too, because TickTick removes the "
                    "start of a task along with its due date"
                )
            merged["startDate"] = explicit["startDate"] = None

        # The open API keeps one date for both, but leaves a start of its own
        # alone when the body names neither.
        body, wanted = merged, {field: merged.get(field) for field in ("startDate", "dueDate")}
        if own_start and all(instant(v) == instant(existing.get(k)) for k, v in wanted.items()):
            body = {k: v for k, v in merged.items() if k not in wanted}
        elif not own_start and kept_start:
            # It goes wherever the due date goes, so do not look for it after.
            del wanted["startDate"]
            explicit.pop("startDate", None)

        updated, synced = send(client.task.update, body, check=look)

        if not synced:
            # No re-read and no reminder clear: both work from local state,
            # and the clear would send the old task back over this update.
            if isinstance(updated, dict) and updated:
                result = dict(updated)
                warnings = [
                    NOT_READ_BACK,
                    *verify_mutation("update", body, updated),
                    *verify_dates(wanted, updated),
                    *warnings,
                ]
            else:
                result = {"id": task_object.id, "outcome": "unconfirmed"}
                warnings.insert(
                    0,
                    "TickTick answered with nothing and your tasks could not be read back, so "
                    f"this update may not have applied. {look} before sending it again.",
                )
                if body is merged:
                    outcome = dict.fromkeys(wanted, wanted["dueDate"])
                    warnings += [f"If it applied, {w}" for w in verify_dates(wanted, outcome)]
            if explicit.get("reminders") == [] and (not existing or existing.get("reminders")):
                warnings.append(
                    "reminders: not removed, because that needs the task read back first. "
                    "Send reminders: [] again on its own."
                )
            result["_verification_warnings"] = warnings
            return format_response(result)

        # An empty / non-dict API response means the server echoed nothing.
        # That is how the open-API update can silently no-op (e.g. trying to
        # reopen a completed recurring occurrence via status:0). Re-read to
        # find out whether the change actually took and tell the caller what
        # to do, instead of returning {"result": ""} that reads as success.
        if not isinstance(updated, dict) or not updated:
            recheck = client.get_by_id(task_object.id)
            if not isinstance(recheck, dict):
                recheck = {}
            asked = {k: v for k, v in explicit.items() if k in UPDATABLE_FIELDS - {"id"}}
            unseen = [k for k, v in asked.items() if not (recheck and _shows(recheck, k, v))]
            unchanged = all(recheck.get(k) == existing.get(k) for k in asked)

            if recheck and unchanged and unseen:
                result = dict(recheck)
                result["outcome"] = "no_op"
                result["error"] = (
                    "the update returned an empty response and a re-read shows it "
                    "did not apply. Re-read with ticktick_get_by_id to confirm the "
                    "current state before retrying."
                )
            else:
                if recheck:
                    recheck, clear_warning = _clear_reminders(client, explicit, recheck)
                    warnings += clear_warning
                result = dict(recheck)
                result["outcome"] = "updated" if recheck and not unseen else "unconfirmed"
                lost = verify_dates(wanted, recheck)
                unseen = [k for k in unseen if not any(w.startswith(f"{k}:") for w in lost)]
                warnings += lost + [
                    f"{key}: the update returned an empty response, and "
                    + (
                        "the task read back does not show the value sent"
                        if recheck
                        else "the task could not be read back"
                    )
                    for key in unseen
                ]
            if warnings:
                result["_verification_warnings"] = warnings
            return format_response(result)

        updated, clear_warning = _clear_reminders(client, explicit, updated)
        warnings = [
            *verify_mutation("update", body, updated),
            *verify_dates(wanted, updated),
            *warnings,
            *clear_warning,
        ]
        result = dict(updated)
        if warnings:
            result["_verification_warnings"] = warnings

        return format_response(result)

    except WriteFailed as exc:
        return format_response(exc.reply)
    except ToolLogicError as exc:
        return format_response({"error": str(exc), "status": "error"})
    except Exception as exc:
        logger.error("ticktick_update_task failed: %s", exc, exc_info=True)
        return format_response(
            {
                "error": f"Failed to update task {getattr(task_object, 'id', '<unknown>')}: {exc}",
                "status": "error",
            }
        )


# --- delete_tasks ---


def _settle_delete(client, ids, listed, failure) -> tuple[list, list, list]:
    """Sort ``ids`` into deleted, not deleted and unknown after a delete that
    TickTick refused in part. ``listed`` holds those in local state before it.

    An id the reply names was refused. If it names nothing but ``ids``, the
    rest were deleted. Otherwise only looking can tell, which takes a good
    sync and a task that was there to be missed.
    """
    refused = set(failure.failed_ids)
    all_named = refused and refused <= set(ids)
    synced = failure.refresh_error is None
    still_there = {t.get("id") for t in client.state["tasks"]} if synced else set()

    gone, failed, unknown = [], [], []
    for i in ids:
        if i in refused or i in still_there:
            failed.append(i)
        elif all_named or (synced and i in listed):
            gone.append(i)
        else:
            unknown.append(i)
    return gone, failed, unknown


def _how_to_check_deleted(ids, listed) -> str:
    """How to find out whether ``ids`` were deleted. Reading one back tells
    only if it was in the task list before: a completed task never is."""
    seen = ", ".join(i for i in ids if i in listed)
    unseen = ", ".join(i for i in ids if i not in listed)
    advice = []
    if seen:
        advice.append(f"Read {seen} with ticktick_get_by_id (an empty answer means it was deleted)")
    if unseen:
        advice.append(
            f"Reading {unseen} back shows nothing, because it was not among your open tasks, "
            "so look for it in the TickTick app"
        )
    return ". ".join(advice)


@mcp.tool(structured_output=False)
@require_ticktick_client
async def ticktick_delete_tasks(
    task_ids: Union[str, List[str]],
    project_id: Optional[str] = None,
) -> str:
    """Delete one or more tasks, and with each task every subtask beneath it.

    Args:
        task_ids (str | list[str]): A single task ID, or a list of IDs.
            An empty list returns an error.
        project_id (str, optional): Used to construct a minimal delete
            payload when ``get_by_id`` cannot find the task locally
            (typical for completed tasks). Accepts the project's name as
            well as its ID (case-insensitive, trimmed; "Inbox" resolves to
            the inbox). Two projects sharing a name is an error, not a
            guess.

    Returns:
        ``{"status": "success", "deleted_count": N, "tasks_deleted_ids":
        [...]}`` on success, counting only the tasks you named. The
        subtasks that went with them are in ``subtasks_deleted``, each with
        its ``id`` and, where known, ``title``; the key is absent when there
        were none. Tasks that could not be matched at all are
        returned as ``status="not_found"`` with ``missing_ids`` /
        ``invalid_ids`` arrays. Partial success surfaces ``warnings``.
        Empty input: ``{"status": "error", "message": "No task IDs..."}``.
        If TickTick refused some of the tasks, ``status`` is ``partial``, or
        ``error`` when none went. ``tasks_deleted_ids`` holds only those
        deleted, ``failed_ids`` those that were not, ``errors`` TickTick's
        reasons, and ``unknown_ids`` those it gave no answer for.
        On failure: ``{"error": "...", "status": "error"}``, with
        ``outcome`` ``not_sent`` (safe to try again), ``refused`` (nothing
        changed) or ``unknown`` (they may be deleted, so check first).

    Agent Usage Guide:
        - For tasks already completed in TickTick, supply ``project_id``
          -- ``get_by_id`` does not see completed tasks.

    Example:
        ticktick_delete_tasks(
            task_ids=["abc123", "def456"],
            project_id="<your-project-id>",
        )
    """
    ids = [task_ids] if isinstance(task_ids, str) else list(task_ids or [])
    refusal = _protected_refusal(ids)
    if refusal is not None:
        return refusal

    try:
        client = TickTickClientSingleton.get_client()

        # Forced first, so the guard, the resolver and the per-id pre-read all
        # work off one refresh. A task missing from a stale snapshot falls to
        # the project_id branch, which deletes using the caller's project
        # rather than the task's own and still reports success.
        refusal = _unread_refusal(client) or _protected_relation_refusal(client, ids)
        if refusal is not None:
            return refusal

        project_id = _resolve_project_id(client, project_id)

        input_was_string = isinstance(task_ids, str)

        if not ids:
            return format_response({"status": "error", "message": "No task IDs provided."})

        tasks_to_delete: list = []
        deleted_ids: list[str] = []
        missing_ids: list[str] = []
        invalid_ids: list[str] = []

        for tid in ids:
            if not isinstance(tid, str) or not tid:
                invalid_ids.append(str(tid))
                continue

            task_obj = client.get_by_id(tid)

            if isinstance(task_obj, dict) and task_obj:
                if "projectId" in task_obj and "title" in task_obj:
                    tasks_to_delete.append(task_obj)
                    deleted_ids.append(tid)
                else:
                    invalid_ids.append(tid)
            elif project_id:
                tasks_to_delete.append({"id": tid, "projectId": project_id})
                deleted_ids.append(tid)
            else:
                missing_ids.append(tid)

        if not tasks_to_delete:
            response: dict[str, Any] = {"status": "not_found"}
            if missing_ids:
                response["missing_ids"] = missing_ids
            if invalid_ids:
                response["invalid_ids"] = invalid_ids
            return format_response(response)

        # Read before the delete, whose own sync drops them from local state.
        beneath = {tid: _descendants(client, tid) for tid in deleted_ids}
        subtasks: dict[str, dict] = {}
        for sub in sum(beneath.values(), []):
            if sub not in deleted_ids:
                title = _lookup(client, sub).get("title")
                subtasks[sub] = {"id": sub, "title": title} if title else {"id": sub}
        listed = {i for i in [*deleted_ids, *subtasks] if _lookup(client, i)}

        payload = tasks_to_delete[0] if input_was_string else tasks_to_delete
        result: dict[str, Any]
        try:
            api_response, synced = send(
                client.task.delete,
                payload,
                check=_how_to_check_deleted(deleted_ids, listed),
            )
            warning_parts = [] if synced else [NOT_READ_BACK]
            result = {
                "status": "success",
                "deleted_count": len(deleted_ids),
                "tasks_deleted_ids": deleted_ids,
                "api_response": api_response,
            }
        except WriteItemsFailed as exc:
            gone, failed, unknown = _settle_delete(client, [*deleted_ids, *subtasks], listed, exc)
            unknown = [i for i in unknown if i in deleted_ids]
            deleted_ids = [i for i in deleted_ids if i in gone]
            went_with = {sub for tid in deleted_ids for sub in beneath[tid]} & set(gone)
            subtasks = {sub: entry for sub, entry in subtasks.items() if sub in went_with}
            result = {
                "status": "partial" if deleted_ids else "error",
                "deleted_count": len(deleted_ids),
                "tasks_deleted_ids": deleted_ids,
                "failed_ids": failed,
                "errors": exc.errors,
                "error": f"TickTick refused part of this: {exc.errors}.",
            }
            if unknown:
                result["unknown_ids"] = unknown
                result["error"] += (
                    " It did not say what became of the tasks in unknown_ids. "
                    f"{_how_to_check_deleted(unknown, listed)} before trying again."
                )
            warning_parts = []
            if exc.refresh_error is not None:
                warning_parts.append("Your tasks could not be read back afterwards")
        if subtasks:
            result["subtasks_deleted"] = list(subtasks.values())
        if missing_ids:
            warning_parts.append(f"Missing IDs not deleted: {', '.join(missing_ids)}")
        if invalid_ids:
            warning_parts.append(f"Invalid IDs skipped: {', '.join(invalid_ids)}")
        if warning_parts:
            result["warnings"] = "; ".join(warning_parts)
        return format_response(result)

    except WriteFailed as exc:
        return format_response(exc.reply)
    except Exception as exc:
        logger.error("ticktick_delete_tasks failed: %s", exc, exc_info=True)
        return format_response({"error": str(exc), "status": "error"})


# --- get_tasks_from_project ---


@mcp.tool(structured_output=False)
@require_ticktick_client
async def ticktick_get_tasks_from_project(project_id: str, detail: str = DETAIL_COMPACT) -> str:
    """Return every open task in a project.

    Args:
        project_id (str): The project's ID or name. Accepts the project's name as well as its ID
            (case-insensitive, trimmed; "Inbox" resolves to the inbox).
            Two projects sharing a name is an error, not a guess.
            List them with ``ticktick_get_all(search="projects")``.
        detail (str, optional): ``"compact"`` (default) or ``"full"``.
            Compact drops the heavy ``content``/``desc``/checklist
            ``items`` blobs and bulky sync metadata, keeping id,
            projectId, title, dueDate, startDate, priority, status,
            isAllDay, timeZone, tags plus a ``contentPreview`` (first
            ~200 chars of content) so keyword search still works. Full
            returns the raw task objects unchanged.

    Returns:
        Compact (default): JSON list of compact task objects. If the
        compact payload would still exceed the size budget, the
        soonest-due tasks are returned and a final ``_truncation_note``
        element reports how many were omitted -- nothing is dropped
        silently.
        Full: JSON list of raw task objects (empty list if none).
        In either view, a last ``_stale_note`` element means your tasks could
        not be refreshed and the list comes from an earlier copy.
        On failure: ``{"error": "...", "status": "error"}``.

    Limitations:
        - Completed tasks are NOT included.
        - Compact output is for browsing only. To edit a task, call
          ``ticktick_update_task`` with its id and only the fields to change.
          Get the full content of a single task with
          ``ticktick_get_by_id``, or pass ``detail="full"``.

    Freshness:
        Local state is synced from the server at most once per throttle
        window (default 15s, ``TICKTICK_MCP_SYNC_TTL_SECONDS``); an edit made
        elsewhere within that window may not be visible yet. Call
        ``ticktick_sync`` to force an immediate refresh.

    Example:
        ticktick_get_tasks_from_project(
            project_id="<your-project-id>"
        )
    """
    try:
        detail = normalise_detail(detail)
    except ValueError as exc:
        return format_response({"error": str(exc), "status": "error"})

    note = None
    try:
        client = TickTickClientSingleton.get_client()

        if not ensure_fresh(client):
            note = stale_note()
        project_id = _resolve_project_id(client, project_id)
        tasks = client.task.get_from_project(project_id)
        if tasks is None:
            tasks = []
        elif isinstance(tasks, dict):
            tasks = [tasks]
        return render_task_list(list(tasks), detail=detail, stale_note=note)
    except Exception as exc:
        logger.error("ticktick_get_tasks_from_project failed: %s", exc, exc_info=True)
        error = f"{exc}. {note}" if note else str(exc)
        return format_response({"error": error, "status": "error"})


# --- complete_task ---


@mcp.tool(structured_output=False)
@require_ticktick_client
async def ticktick_complete_task(task_id: str) -> str:
    """Mark a task as completed.

    Completing a task here also records it as processed, so it does not come
    back from ``ticktick_get_unprocessed_completions``. That queue is for
    completions made elsewhere, where a note may be waiting to be read.
    There is no need to call ``ticktick_mark_completion_processed``
    afterwards.

    Args:
        task_id (str): The task's full ID.

    Returns:
        After a completion call, a JSON object carrying ``outcome``.
        ``completed``: the task is no longer open. It has usually left the
        active list, so no task object comes back; one that can still be read
        is returned at status=2. If ``_verification_warnings`` says your tasks
        could not be read back, a recurring task answers this too, without
        its next occurrence.
        ``completed_recurring``: the next occurrence, at status=0, with
        ``next_occurrence_id``.
        ``uncertain``: the completion did not show. A non-recurring task is
        still open, or a recurring one kept its dates.
        ``_verification_warnings`` says which.
        ``completion_recorded`` reports whether the local record was
        written. Present only when a non-recurring task was seen to
        complete, and then the task is complete whichever it says. Absent
        wherever nothing was recorded: every recurring completion,
        ``outcome: "uncertain"``, and one that could not be read back.
        Missing task: ``{"status": "not_found", "error": "..."}``.
        Other failures: ``{"error": "...", "status": "error"}``, with
        ``outcome`` ``not_sent`` (safe to try again), ``refused`` (nothing
        changed) or ``unknown`` (it may be completed, so check first:
        completing a recurring task twice skips an occurrence).

    Limitations:
        - Once completed, the ``content`` field becomes immutable.
          Update content with resolution notes BEFORE calling this tool.
        - A recurring task's completion is never recorded, whatever the
          outcome: completing one files the completed instance under an id
          this tool never sees. That instance reaches the unprocessed queue.
          Do not mark the series id processed by hand instead; it is not the
          id the queue is showing.

    Example:
        ticktick_complete_task(task_id="60ca9dbc8f08516d9dd56324")
    """
    refusal = _protected_refusal((task_id,))
    if refusal is not None:
        return refusal

    try:
        client = TickTickClientSingleton.get_client()

        # Sync before reading the body we are about to POST to /complete.
        refusal = _unread_refusal(client) or _protected_relation_refusal(
            client, (task_id,), own_parent=False
        )
        if refusal is not None:
            return refusal

        task_obj = client.get_by_id(task_id)
        if not isinstance(task_obj, dict) or not task_obj or "projectId" not in task_obj:
            return format_response(
                {
                    "status": "not_found",
                    "error": f"Task not found: {task_id}",
                }
            )

        recurring = _is_recurring(task_obj)
        date = task_obj.get("dueDate") or task_obj.get("startDate")
        check = (
            "Completing it twice would skip an occurrence, so read the task with "
            "ticktick_get_by_id and see whether it "
            f"{f'has moved on from {date}' if date else 'is still there'} (an empty answer "
            "means it was completed and no occurrence is left)"
            if recurring
            else "Read the task with ticktick_get_by_id (an empty answer means it was completed)"
        )
        _, synced = send(client.task.complete, task_obj, check=check)

        if not synced:
            # Not recorded: the empty reply does not show whether it took, and a
            # record of one that did not would hide the real one later.
            return format_response(
                {"outcome": "completed", "_verification_warnings": [NOT_READ_BACK]}
            )

        refetched = client.get_by_id(task_id)

        # A recurring task rolls forward on completion: the SAME id reappears
        # as the next occurrence (status 0, due date advanced). It is open
        # either way, so only its dates tell a completion that took from one
        # that did not.
        rolled_forward = (
            recurring
            and isinstance(refetched, dict)
            and refetched
            and refetched.get("status", 0) != 2
        )
        if rolled_forward:
            result = dict(refetched)
            if any(refetched.get(d) != task_obj.get(d) for d in ("startDate", "dueDate")):
                result["outcome"] = "completed_recurring"
                result["next_occurrence_id"] = refetched.get("id")
            else:
                result["outcome"] = "uncertain"
                result["_verification_warnings"] = [
                    "post-complete verification failed: the task's dates did not move to a "
                    "next occurrence. Check it in the TickTick app before completing it "
                    "again, which could skip one."
                ]
            return format_response(result)

        if not isinstance(refetched, dict) or not refetched:
            # Task left the active list (completed in place). For both
            # non-recurring tasks and recurring tasks with no live rule this
            # is the normal success signal.
            payload = {"outcome": "completed"}
            if not recurring:
                payload["completion_recorded"] = _record_completion(task_id, task_obj, None)
            return format_response(payload)

        result = dict(refetched)
        if refetched.get("status", 0) == 2:
            result["outcome"] = "completed"
            # Recurrence is the discriminator, not the outcome: a recurring
            # task files its completed instance under an id this call never
            # sees, so a row under the id it does have is keyed on the wrong
            # one whichever branch it arrives through.
            if not recurring:
                result["completion_recorded"] = _record_completion(
                    task_id, task_obj, refetched.get("completedTime")
                )
        else:
            # Not recurring, yet still open. Something did not take, and
            # calling it "completed" would assert a success we cannot back.
            result["outcome"] = "uncertain"
            result["_verification_warnings"] = [
                "post-complete verification failed: status still indicates open"
            ]
        return format_response(result)

    except WriteFailed as exc:
        return format_response(exc.reply)
    except Exception as exc:
        logger.error("ticktick_complete_task failed: %s", exc, exc_info=True)
        return format_response({"error": str(exc), "status": "error"})


# --- move_task ---


@mcp.tool(structured_output=False)
@require_ticktick_client
async def ticktick_move_task(task_id: str, new_project_id: str) -> str:
    """Move a task into a different project.

    Args:
        task_id (str): The task's full ID.
        new_project_id (str): Destination project's ID or name.
            Accepts the project's name as well as its ID
            (case-insensitive, trimmed; "Inbox" resolves to the inbox).
            Two projects sharing a name is an error, not a guess.

    Returns:
        JSON object containing the moved task. If the target project
        cannot be looked up locally, the move is still attempted.
        Missing source task (no projectId field):
        ``{"status": "not_found", ...}``.
        Other failures: ``{"error": "...", "status": "error"}``, with
        ``outcome`` ``not_sent`` (safe to try again), ``refused`` (nothing
        changed) or ``unknown`` (it may have moved, so check first).

    Example:
        ticktick_move_task(
            task_id="60ca9dbc8f08516d9dd56324",
            new_project_id="<your-project-id>",
        )
    """
    refusal = _protected_refusal((task_id,))
    if refusal is not None:
        return refusal

    try:
        client = TickTickClientSingleton.get_client()

        # Forced first, so the guard, the resolver and the pre-read all work
        # off one refresh. task.move() takes fromProjectId out of the body
        # fetched here, so a snapshot inside the throttle window would move the
        # task out of the wrong project.
        refusal = _unread_refusal(client) or _protected_relation_refusal(client, (task_id,))
        if refusal is not None:
            return refusal

        new_project_id = _resolve_project_id(client, new_project_id)
        task_obj = client.get_by_id(task_id)
        if isinstance(task_obj, dict) and task_obj and "projectId" not in task_obj:
            return format_response(
                {
                    "status": "not_found",
                    "error": f"Task {task_id} found but has no projectId.",
                }
            )

        # If get_by_id returned None we let the next line raise; the
        # outer except wraps it as a generic error -- the documented
        # behaviour the test suite pins.
        _project_id_source = task_obj["projectId"]  # noqa: F841

        # Best-effort target project lookup; warn but continue if missing.
        try:
            client.get_by_id(new_project_id)
        except Exception as exc:
            logger.debug("Target project lookup failed: %s", exc)

        moved, synced = send(client.task.move, task_obj, new_project_id)
        if not synced:
            moved = {
                **task_obj,
                "projectId": new_project_id,
                "_verification_warnings": [NOT_READ_BACK],
            }
        return format_response(moved if isinstance(moved, dict) else {"result": moved})

    except WriteFailed as exc:
        return format_response(exc.reply)
    except WriteItemsFailed as exc:
        return format_response(refused_item(exc, task_id))
    except Exception as exc:
        logger.error("ticktick_move_task failed: %s", exc, exc_info=True)
        return format_response(
            {
                "error": f"Failed to move task: {exc}",
                "status": "error",
            }
        )


# --- make_subtask ---


@mcp.tool(structured_output=False)
@require_ticktick_client
async def ticktick_make_subtask(parent_task_id: str, child_task_id: str) -> str:
    """Nest ``child_task_id`` under ``parent_task_id``.

    Args:
        parent_task_id (str): The parent task's ID.
        child_task_id (str): The task to become a subtask. Must differ
            from ``parent_task_id`` and live in the same project.

    Returns:
        On success: ``{"status": "success", "updated_parent_task": ...,
        "api_response": ...}``. ``updated_parent_task`` is absent when the
        change was made but could not be read back.
        Missing child / parent: ``{"status": "not_found", "error": "..."}``.
        Cross-project: ``{"error": "...same project...",
        "child_project": "...", "parent_project": "..."}``.
        Other failures: ``{"error": "...", "status": "error"}``, with
        ``outcome`` ``not_sent`` (safe to try again), ``refused`` (nothing
        changed) or ``unknown`` (it may be nested, so check first).

    Example:
        ticktick_make_subtask(
            parent_task_id="60ca9dbc8f08516d9dd56324",
            child_task_id="60ca9dbc8f08516d9dd56325",
        )
    """
    refusal = _protected_refusal((parent_task_id, child_task_id))
    if refusal is not None:
        return refusal

    try:
        if not isinstance(parent_task_id, str) or not parent_task_id:
            return format_response(
                {"error": "parent_task_id must be a non-empty string", "status": "error"}
            )
        if not isinstance(child_task_id, str) or not child_task_id:
            return format_response(
                {"error": "child_task_id must be a non-empty string", "status": "error"}
            )
        if parent_task_id == child_task_id:
            return format_response(
                {
                    "error": "parent_task_id and child_task_id cannot be the same",
                    "status": "error",
                }
            )

        client = TickTickClientSingleton.get_client()

        # Forced first, so the guard and both pre-reads work off one refresh.
        # Both ends are read from local state and sent back.
        refusal = _unread_refusal(client) or _protected_relation_refusal(
            client, (parent_task_id, child_task_id)
        )
        if refusal is not None:
            return refusal

        child = client.get_by_id(child_task_id)
        if not isinstance(child, dict) or not child:
            return format_response(
                {
                    "status": "not_found",
                    "error": f"Child task not found: {child_task_id}",
                }
            )

        parent = client.get_by_id(parent_task_id)
        if not isinstance(parent, dict) or not parent:
            return format_response(
                {
                    "status": "not_found",
                    "error": f"Parent task not found: {parent_task_id}",
                }
            )

        child_project = child.get("projectId")
        parent_project = parent.get("projectId")
        if child_project != parent_project:
            return format_response(
                {
                    "error": "Parent and child must be in the same project.",
                    "child_project": child_project,
                    "parent_project": parent_project,
                }
            )

        api_response, synced = send(client.task.make_subtask, child, parent_task_id)
        if not synced:
            return format_response(
                {
                    "status": "success",
                    "api_response": api_response,
                    "_verification_warnings": [NOT_READ_BACK],
                }
            )
        updated_parent = client.get_by_id(parent_task_id)

        return format_response(
            {
                "status": "success",
                "updated_parent_task": updated_parent
                if isinstance(updated_parent, dict)
                else parent,
                "api_response": api_response,
            }
        )

    except WriteFailed as exc:
        return format_response(exc.reply)
    except WriteItemsFailed as exc:
        return format_response(refused_item(exc, child_task_id))
    except Exception as exc:
        logger.error("ticktick_make_subtask failed: %s", exc, exc_info=True)
        return format_response({"error": str(exc), "status": "error"})


# --- get_by_id ---


@mcp.tool(structured_output=False)
@require_ticktick_client
async def ticktick_get_by_id(obj_id: str) -> str:
    """Look up any object (task, project, tag) by its ID.

    Args:
        obj_id (str): The object's full ID.

    Returns:
        JSON object of the matching record, or an empty object ``{}`` if
        nothing has that id. Branch on emptiness.
        If your tasks could not be refreshed, a record found carries
        ``_stale_note``, and one not found is an error rather than ``{}``.
        On failure: ``{"error": "...", "status": "error"}``.

    Freshness:
        Local state is synced from the server at most once per throttle
        window (default 15s, ``TICKTICK_MCP_SYNC_TTL_SECONDS``); an edit made
        elsewhere within that window may not be visible yet. Call
        ``ticktick_sync`` to force an immediate refresh.

    Example:
        ticktick_get_by_id(obj_id="60ca9dbc8f08516d9dd56324")
    """
    try:
        client = TickTickClientSingleton.get_client()
        fresh = ensure_fresh(client)
        obj = client.get_by_id(obj_id)
        if fresh:
            return format_response(obj)
        if not obj:
            return format_response(
                {"error": f"{obj_id!r} was not found. {stale_note()}", "status": "error"}
            )
        return format_response({**obj, "_stale_note": stale_note()})
    except Exception as exc:
        logger.error("ticktick_get_by_id failed: %s", exc, exc_info=True)
        return format_response({"error": str(exc), "status": "error"})


# --- get_all ---


@mcp.tool(structured_output=False)
@require_ticktick_client
async def ticktick_get_all(search: str, detail: str = DETAIL_COMPACT) -> str:
    """Dump everything of a single kind from the local sync state.

    Args:
        search (str): Either ``"projects"`` or ``"tags"``
            (case-insensitive).
        detail (str, optional): ``"compact"`` (default) or ``"full"``.
            Accepted for parity with the other list tools and validated
            here. It has no effect: both searches return non-task records
            in full.

    Returns:
        For ``"projects"``: JSON list, inbox prepended as
        ``{"id": <inbox>, "name": "Inbox"}``.
        For ``"tags"``: JSON list of tag objects.
        For ``"tasks"`` or any other value: ``{"error": "...",
        "status": "error"}``.

    Limitations:
        - It does not list tasks. ``"tasks"`` is answered with an error,
          without a sync of its own. List open tasks with
          ``ticktick_filter_tasks(filter_criteria={"status": "uncompleted"})``,
          or one project's with ``ticktick_get_tasks_from_project``.

    Example:
        ticktick_get_all(search="projects")
    """
    try:
        normalise_detail(detail)
    except ValueError as exc:
        return format_response({"error": str(exc), "status": "error"})

    try:
        key = (search or "").strip().lower()
        if key == "tasks":
            return format_response(
                {
                    "error": (
                        "ticktick_get_all does not list tasks. Use ticktick_filter_tasks with "
                        'filter_criteria={"status": "uncompleted"} for every open task, or '
                        "ticktick_get_tasks_from_project for one project."
                    ),
                    "status": "error",
                }
            )

        client = TickTickClientSingleton.get_client()
        if not ensure_fresh(client, force=True):
            error = f"{last_error()}. {when_to_retry()}"
            return format_response({"error": error, "status": "error"})

        if key == "projects":
            projects = list(client.state.get("projects", []) or [])
            inbox_id = getattr(client, "inbox_id", None)
            result_list = []
            if inbox_id:
                result_list.append({"id": inbox_id, "name": "Inbox"})
            result_list.extend(projects)
            return format_response(result_list)
        if key == "tags":
            return format_response(list(client.state.get("tags", []) or []))

        return format_response(
            {
                "error": (f"Invalid search type {search!r}. Use 'projects' or 'tags'."),
                "status": "error",
            }
        )
    except Exception as exc:
        logger.error("ticktick_get_all failed: %s", exc, exc_info=True)
        return format_response({"error": str(exc), "status": "error"})


# --- sync ---


@mcp.tool(structured_output=False)
@require_ticktick_client
async def ticktick_sync() -> str:
    """Force an immediate refresh of TickTick state from the server.

    The active-read tools (``ticktick_get_by_id``,
    ``ticktick_get_tasks_from_project``, ``ticktick_filter_tasks``) already
    auto-refresh at most once per throttle window (default 15s, overridable
    via ``TICKTICK_MCP_SYNC_TTL_SECONDS``). Call this when you need an
    immediate refresh -- e.g. you just changed something in the TickTick app
    on another device, or a read looks stale and you want to be certain
    before acting.

    Returns:
        ``{"status": "synced", "task_count": N, "project_count": M}`` on
        success. ``{"status": "error", "detail": "..."}`` if the refresh
        failed -- the previous (stale) state is still served by the read
        tools, so callers can continue with reduced confidence.

    Example:
        ticktick_sync()
    """
    try:
        client = TickTickClientSingleton.get_client()
        if not ensure_fresh(client, force=True):
            return format_response(
                {
                    "status": "error",
                    "detail": (
                        f"sync failed ({last_error()}); previous state is still being served. "
                        f"{when_to_retry()}"
                    ),
                }
            )
        tasks = client.state.get("tasks", []) or []
        projects = client.state.get("projects", []) or []
        return format_response(
            {
                "status": "synced",
                "task_count": len(tasks),
                "project_count": len(projects),
            }
        )
    except Exception as exc:
        logger.error("ticktick_sync failed: %s", exc, exc_info=True)
        return format_response({"status": "error", "detail": str(exc)})
