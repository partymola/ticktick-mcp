"""A date window means days on the account's calendar, not the host's.

The two account zones sit on opposite sides of the date line, so no host zone
gives the right answer for both.
"""

import asyncio
import json
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

from ticktick_mcp.tools.filter_tools import _build_property_filter, ticktick_filter_tasks

EAST = "Pacific/Kiritimati"  # UTC+14
WEST = "Pacific/Pago_Pago"  # UTC-11
NOON_UTC = "2026-06-14T12:00:00.000+0000"  # 15 June in EAST, 14 June in WEST


def _filter(account_zone, **criteria):
    client = MagicMock()
    client.state = {"projects": [], "tasks": [], "tags": []}
    client.time_zone = account_zone
    with (
        patch(
            "ticktick_mcp.tools.filter_tools.TickTickClientSingleton.get_client",
            return_value=client,
        ),
        patch(
            "ticktick_mcp.tools.filter_tools._get_all_tasks_from_ticktick",
            return_value=[{"id": "t1", "status": 0, "dueDate": NOON_UTC}],
        ),
    ):
        reply = json.loads(asyncio.run(ticktick_filter_tasks(criteria)))
    assert isinstance(reply, list), reply
    return [t["id"] for t in reply]


def _on(day):
    return {"due_start_date": day, "due_end_date": day}


@pytest.mark.parametrize(
    "zone, due_day, other_day",
    [(EAST, "2026-06-15", "2026-06-14"), (WEST, "2026-06-14", "2026-06-15")],
)
def test_a_due_window_without_tz_is_read_in_the_accounts_zone(zone, due_day, other_day):
    assert _filter(zone, **_on(due_day)) == ["t1"]
    assert _filter(zone, **_on(other_day)) == []


@pytest.mark.parametrize("zone, day", [(EAST, "2026-06-15"), (WEST, "2026-06-14")])
def test_a_named_tz_wins_over_the_accounts(zone, day):
    account = WEST if zone == EAST else EAST
    assert _filter(account, tz=zone, **_on(day)) == ["t1"]


@pytest.mark.parametrize("zone, day", [(EAST, "2026-06-15"), (WEST, "2026-06-14")])
@pytest.mark.parametrize("time", ["T00:00:00Z", "T23:59:59Z", "T00:30:00+14:00", "T23:30:00-11:00"])
def test_a_bound_keeps_the_day_it_was_written_with(zone, day, time):
    """An offset says nothing about which day was meant, and converting it to
    any clock can move the bound to the day before or after."""
    assert _filter(zone, **_on(day + time)) == ["t1"]
    start, end = f"{day}T00:00:00Z", f"{day}T23:59:59Z"
    assert _filter(zone, due_start_date=start, due_end_date=end) == ["t1"]


@pytest.mark.parametrize("zone", [EAST, WEST])
@pytest.mark.parametrize("bound", ["2026-06-15T00:00:00Z", "2026-06-15T23:59:59Z"])
def test_a_completion_bound_does_too(zone, bound):
    criteria = {
        "status": "completed",
        "completion_start_date": bound,
        "completion_end_date": bound,
    }
    window = _build_property_filter(criteria, ZoneInfo(zone))[0].completion_date_filter
    assert window.start_date.date().isoformat() == "2026-06-15"
    assert window.end_date.date().isoformat() == "2026-06-15"


@pytest.mark.parametrize("bad", ["not-a-date", 7])
def test_a_bound_that_is_no_date_is_refused_by_name(bad):
    with pytest.raises(ValueError, match="due_start_date"):
        _build_property_filter({"due_start_date": bad}, ZoneInfo(WEST))


@pytest.mark.parametrize("unusable", ["", "Not/AZone", None])
def test_an_account_zone_that_cannot_be_read_does_not_fail_the_filter(unusable):
    assert _filter(unusable, due_start_date="2026-06-01", due_end_date="2026-06-30") == ["t1"]
