"""A date an update gives without an offset is a local one, and is sent as such.

TickTick stores it as UTC, whatever zone the task is in, and says nothing.
"""

import asyncio
import datetime
import json
from unittest.mock import patch

import pytest

from ticktick_mcp.tools import task_tools
from ticktick_mcp.tools.task_tools import TaskObject, ticktick_create_task, update_task

from .fake_account import FakeAccount, task

LONDON, LA, TOKYO = "Europe/London", "America/Los_Angeles", "Asia/Tokyo"
EVENING = "2027-07-05T20:45:00"  # a Monday, and already Tuesday in UTC for Los Angeles


def run(fake, call):
    with patch(
        "ticktick_mcp.tools.task_tools.TickTickClientSingleton.get_client", return_value=fake
    ):
        return json.loads(asyncio.run(call))


def update(fake, **fields):
    return run(fake, update_task({"id": "t1", **fields}))


def sent(fake):
    ((_, body),) = fake.sent
    return body


@pytest.mark.parametrize("field", ["startDate", "dueDate"])
@pytest.mark.parametrize(
    "given, own, account, stored",
    [
        ({"timeZone": TOKYO}, LA, LONDON, "2027-07-05T11:45:00+0000"),
        ({}, LA, LONDON, "2027-07-06T03:45:00+0000"),
        ({}, LONDON, LA, "2027-07-05T19:45:00+0000"),
        ({}, None, LA, "2027-07-06T03:45:00+0000"),
        ({"timeZone": None}, LA, LONDON, "2027-07-06T03:45:00+0000"),
        ({"timeZone": ""}, LA, LONDON, "2027-07-06T03:45:00+0000"),
    ],
    ids=["sent", "own", "own, not account", "account", "null is not sent", "nor is empty"],
)
def test_the_zone_is_the_one_sent_then_the_tasks_then_the_accounts(
    field, given, own, account, stored
):
    fake = FakeAccount(task(timeZone=own))
    fake.time_zone = account
    result = update(fake, **{field: EVENING}, expectedDayOfWeek="Monday", **given)
    assert "error" not in result
    assert sent(fake)[field] == stored


@pytest.mark.parametrize(
    "written", ["2027-07-05T20:45:00+01:00", "2027-07-05T19:45:00Z", "2027-07-05T19:45:00.000+0000"]
)
def test_a_date_with_an_offset_is_sent_as_written(written):
    fake = FakeAccount(task(timeZone=LA))
    update(fake, startDate=written, dueDate=written, expectedDayOfWeek="Monday")
    assert (sent(fake)["startDate"], sent(fake)["dueDate"]) == (written, written)


def test_start_and_due_are_each_read_as_they_are_written():
    fake = FakeAccount(task(timeZone=LA))
    due = "2027-07-05T20:45:00+01:00"
    update(fake, startDate="2027-07-05T09:00:00", dueDate=due, expectedDayOfWeek="Monday")
    assert sent(fake)["startDate"] == "2027-07-05T16:00:00+0000"
    assert sent(fake)["dueDate"] == due


@pytest.mark.parametrize(
    "zone, stored", [(LA, "2027-07-05T07:00:00+0000"), (TOKYO, "2027-07-04T15:00:00+0000")]
)
@pytest.mark.parametrize("written", ["2027-07-05", "2027-07-05T00:00:00"])
def test_an_all_day_task_keeps_the_day_written(zone, stored, written):
    """An all-day task is stored as midnight in its own zone."""
    fake = FakeAccount(task(timeZone=zone, isAllDay=True))
    update(fake, startDate=written, dueDate=written, expectedDayOfWeek="Monday")
    assert (sent(fake)["startDate"], sent(fake)["dueDate"]) == (stored, stored)


def test_the_weekday_is_that_of_the_day_written():
    fake = FakeAccount(task(timeZone=LA))
    assert "falls on Monday" in update(fake, dueDate=EVENING, expectedDayOfWeek="Tuesday")["error"]
    assert fake.sent == []
    assert "error" not in update(fake, dueDate=EVENING, expectedDayOfWeek="Monday")


@pytest.mark.parametrize("own", [LA, None])
def test_the_date_a_task_already_has_needs_no_weekday(own):
    held = "2027-07-06T03:45:00.000+0000"
    fake = FakeAccount(task(timeZone=own, dueDate=held))
    fake.time_zone = LA
    assert "error" not in update(fake, dueDate=EVENING)
    assert "expectedDayOfWeek is missing" in update(fake, dueDate="2027-07-06T03:45:00")["error"]


def test_a_date_read_back_as_the_moment_meant_is_confirmed():
    fake = FakeAccount(task(timeZone=LA))
    fake.empty_reply = True
    result = update(fake, dueDate=EVENING, expectedDayOfWeek="Monday")
    assert result["outcome"] == "updated"
    assert "_verification_warnings" not in result


def test_a_guess_at_the_zone_is_said():
    """A completed task is not in the list, so its own zone is not known."""

    def warnings(**fields):
        fake = FakeAccount(task(timeZone=LA, status=2))
        result = update(fake, projectId="p1", expectedDayOfWeek="Monday", **fields)
        assert "error" not in result
        return sent(fake)["dueDate"], result.get("_verification_warnings", [])

    due, (warning,) = warnings(dueDate=EVENING)
    assert due == "2027-07-05T19:45:00+0000"
    assert warning.startswith("dueDate:") and LONDON in warning
    assert warnings(dueDate=EVENING, timeZone=TOKYO) == ("2027-07-05T11:45:00+0000", [])
    assert warnings(dueDate=EVENING + "+01:00")[1] == []


@pytest.mark.parametrize("own, given", [(LA, {"timeZone": "Mars/Base"}), ("Mars/Base", {})])
def test_a_zone_nobody_knows_is_refused_rather_than_replaced(own, given):
    fake = FakeAccount(task(timeZone=own))
    with patch.object(task_tools, "_forget_completion") as forget:
        result = update(fake, startDate=EVENING, status=0, **given)
    assert result["status"] == "error"
    assert "Mars/Base" in result["error"] and "startDate" in result["error"]
    assert "offset" in result["error"]
    assert fake.sent == []
    forget.assert_not_called()


def test_an_unknown_zone_does_not_matter_to_a_date_with_an_offset():
    fake = FakeAccount(task(timeZone="Mars/Base"))
    assert "error" not in update(fake, startDate=EVENING + "+01:00")


@pytest.mark.parametrize("field", ["startDate", "dueDate"])
def test_a_date_nobody_can_read_is_refused(field):
    fake = FakeAccount(task(timeZone=LA))
    error = update(fake, **{field: "whenever"})["error"]
    assert "whenever" in error and field in error
    assert fake.sent == []


def test_removing_the_dates_still_sends_null():
    fake = FakeAccount(task(timeZone=LA, startDate=EVENING, dueDate=EVENING))
    update(fake, startDate=None, dueDate=None)
    assert (sent(fake)["startDate"], sent(fake)["dueDate"]) == (None, None)


def test_a_date_object_is_read_the_same_way():
    fake = FakeAccount(task(timeZone=LA))
    start = datetime.datetime.fromisoformat(EVENING)
    run(fake, update_task(TaskObject(id="t1", startDate=start)))
    assert sent(fake)["startDate"] == "2027-07-06T03:45:00+0000"


@pytest.mark.parametrize("due", [EVENING, "2027-07-05", "2027-10-31T01:30:00"])
def test_creating_and_updating_read_a_date_alike(due):
    """The last falls in the hour London's clocks repeat."""
    day = datetime.date.fromisoformat(due[:10]).strftime("%A")
    created, updated = FakeAccount(), FakeAccount(task(timeZone=LONDON))
    run(created, ticktick_create_task(title="T", due_date=due, expected_day_of_week=day))
    update(updated, dueDate=due, expectedDayOfWeek=day)
    assert sent(created)["dueDate"] == sent(updated)["dueDate"]


@pytest.mark.parametrize("field", ["start_date", "due_date"])
def test_creating_in_a_zone_nobody_knows_says_so(field):
    fake = FakeAccount()
    call = ticktick_create_task(
        title="T", **{field: EVENING}, expected_day_of_week="Monday", time_zone="Mars/Base"
    )
    error = run(fake, call)["error"]
    assert "Mars/Base" in error and "offset" in error
    assert fake.sent == []
