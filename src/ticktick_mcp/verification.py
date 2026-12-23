"""Read-after-write verification for TickTick API mutations.

This module is intentionally free of package-internal imports so it can be
tested without triggering the TickTick client/config import chain.
"""

import datetime
import logging
from typing import Any, Optional


def instant(value: Any) -> Optional[datetime.datetime]:
    """A date string as a moment to compare, or ``None`` if it is not one."""
    try:
        return datetime.datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def verify_dates(wanted: dict, actual: dict) -> list:
    """Name each date in ``wanted`` that ``actual`` holds as another moment.

    The open API keeps one date for both, so a start before the due date is
    lost. A date that came back missing is for :func:`verify_mutation`.
    """
    warnings = []
    kept = actual.get("dueDate")
    for field in ("startDate", "dueDate"):
        asked, held = wanted.get(field), actual.get(field)
        if not asked or not held or instant(asked) == instant(held):
            continue
        if field == "startDate" and wanted.get("dueDate") and instant(held) == instant(kept):
            warnings.append(
                f"startDate: {asked} was not kept. TickTick keeps only one date for a task "
                f"changed from here, and that is the due date, {kept}. To give a task a start "
                "that differs from its due date, set it in the TickTick app."
            )
        else:
            warnings.append(f"{field}: asked for {asked}, but TickTick holds {held}")
    return warnings


def verify_mutation(operation: str, expected: dict, actual: dict) -> list:
    """
    Verify that API response matches what was requested.
    Returns list of mismatch descriptions. Empty list = all verified.

    Checks exact value for title/content/priority.
    Checks presence for date, recurrence and reminder fields, where format may
    differ: a value sent must not come back missing, nor as an empty list. An
    empty value sent asserts nothing, because TickTick leaves an empty reminder
    list out of its response.
    """
    if not isinstance(actual, dict):
        return [f"API returned non-dict response: {type(actual)}"]

    mismatches = []

    EXACT_FIELDS = {"title", "content", "priority"}
    PRESENCE_FIELDS = {"dueDate", "startDate", "timeZone", "reminders", "repeat", "repeatFlag"}

    for field in EXACT_FIELDS:
        if field in expected and expected[field] is not None:
            actual_val = actual.get(field)
            if actual_val != expected[field]:
                mismatches.append(
                    f"{field}: sent '{expected[field]}' but API returned '{actual_val}'"
                )

    for field in PRESENCE_FIELDS:
        returned = actual.get(field)
        if expected.get(field) and returned in (None, []):
            mismatches.append(f"{field}: was set but API returned {returned!r} (data may be lost)")

    if mismatches:
        logging.warning(f"Verification failed after {operation}: {'; '.join(mismatches)}")

    return mismatches
