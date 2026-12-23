"""A task that starts and is due at different times.

TickTick's app can make one, and the open API cannot: a body with two different
dates, or with one of them, leaves the task with a single date. ``FakeAccount``
does the same.
"""

import asyncio
import json
from unittest.mock import patch

import pytest

from ticktick_mcp.tools.task_tools import ticktick_create_task, update_task
from ticktick_mcp.verification import verify_dates

from .fake_account import FakeAccount, task

START, DUE = "2027-07-05T08:00:00.000+0000", "2027-07-06T16:00:00.000+0000"
LATER = "2027-07-08T16:00:00.000+0000"  # a Thursday
RANGE = {"startDate": START, "dueDate": DUE, "timeZone": "Europe/London", "isAllDay": False}
PLAIN = {**RANGE, "startDate": DUE}


def run(fake, call):
    with patch(
        "ticktick_mcp.tools.task_tools.TickTickClientSingleton.get_client", return_value=fake
    ):
        return json.loads(asyncio.run(call))


def update(fake, **fields):
    return run(fake, update_task({"id": "t1", **fields}))


def dates(fake, task_id="t1"):
    return fake.server[task_id].get("startDate"), fake.server[task_id].get("dueDate")


def about_dates(result):
    warnings = result.get("_verification_warnings", [])
    return [w for w in warnings if w.startswith(("startDate", "dueDate"))]


UNTOUCHED = {
    "neither": {},
    "both, as stored": {"startDate": START, "dueDate": DUE},
    "both, written otherwise": {"startDate": "2027-07-05T09:00:00", "dueDate": "2027-07-06T17:00"},
    "due, as stored": {"dueDate": DUE},
    "start, as stored": {"startDate": START},
}


@pytest.mark.parametrize("given", UNTOUCHED.values(), ids=UNTOUCHED)
@pytest.mark.parametrize("empty_reply", [False, True])
def test_a_range_nobody_changed_survives_an_update(given, empty_reply):
    fake = FakeAccount(task(**RANGE))
    fake.empty_reply = empty_reply
    result = update(fake, title="New", **given)
    ((_, body),) = fake.sent
    assert not {"startDate", "dueDate"} & body.keys()
    assert dates(fake) == (START, DUE)
    assert fake.server["t1"]["title"] == result["title"] == "New"
    assert "_verification_warnings" not in result


def test_a_reply_without_the_dates_not_sent_is_no_loss():
    fake = FakeAccount(task(**RANGE))
    fake.echo = {"startDate": None, "dueDate": None}
    assert "_verification_warnings" not in update(fake, title="New")


def test_a_whole_range_can_be_sent_back():
    fake = FakeAccount(task(**RANGE))
    update(fake, **{**task(**RANGE), "title": "New"})
    assert dates(fake) == (START, DUE)


def test_a_range_survives_its_reminders_being_removed():
    """The one update that goes through the app's own route."""
    fake = FakeAccount(task(**RANGE, reminders=["TRIGGER:-PT30M"]))
    fake.echo = {"reminders": ["TRIGGER:-PT30M"]}
    update(fake, reminders=[])
    assert dates(fake) == (START, DUE)


def test_the_copy_judged_is_the_fresh_one():
    """The range was made in the app since the last sync."""
    fake = FakeAccount(task(**PLAIN))
    fake.server["t1"]["startDate"] = START
    update(fake, title="New")
    assert dates(fake) == (START, DUE)


def test_an_open_start_is_left_alone():
    """A start with no due date is not one date either."""
    fake = FakeAccount(task(startDate=START, dueDate=None))
    assert "_verification_warnings" not in update(fake, title="New")
    assert dates(fake) == (START, None)


@pytest.mark.parametrize("stored", [PLAIN, {"dueDate": DUE}], ids=["both equal", "due only"])
def test_a_task_with_one_date_is_sent_with_it(stored):
    fake = FakeAccount(task(**stored))
    update(fake, title="New")
    assert fake.sent[0][1]["dueDate"] == DUE


LOST = {
    "due moved": ({"dueDate": LATER}, START, LATER),
    "start moved": ({"startDate": "2027-07-04T08:00:00Z"}, "2027-07-04T08:00:00Z", DUE),
    "both moved": ({"startDate": "2027-07-07T08:00:00Z", "dueDate": LATER}, "2027-07-07", LATER),
}


@pytest.mark.parametrize("given, lost, kept", LOST.values(), ids=LOST)
@pytest.mark.parametrize("empty_reply", [False, True])
def test_a_range_that_an_update_ends_is_said(given, lost, kept, empty_reply):
    fake = FakeAccount(task(**RANGE))
    fake.empty_reply = empty_reply
    result = update(fake, expectedDayOfWeek="Thursday", **given)
    assert dates(fake) == (kept, kept)
    (warning,) = about_dates(result)
    assert warning.startswith("startDate:")
    assert lost in warning and kept in warning
    assert "due date" in warning and "TickTick app" in warning
    assert "error" not in result


def test_it_is_said_when_the_tasks_could_not_be_read_back():
    fake = FakeAccount(task(**RANGE))
    fake.lost_after_write = True
    result = update(fake, dueDate=LATER, expectedDayOfWeek="Thursday")
    assert len(about_dates(result)) == 1


def test_a_start_asked_for_on_a_task_with_one_date_is_said_to_be_lost():
    fake = FakeAccount(task(**PLAIN))
    (warning,) = about_dates(update(fake, startDate=START))
    assert START in warning
    assert dates(fake) == (DUE, DUE)


ONE_DATE = {
    "due moved": (PLAIN, {"dueDate": LATER, "expectedDayOfWeek": "Thursday"}),
    "both moved together": (
        PLAIN,
        {"startDate": LATER, "dueDate": LATER, "expectedDayOfWeek": "Thursday"},
    ),
    "title only": (PLAIN, {"title": "New"}),
    "due moved, sent back whole": (
        PLAIN,
        {**task(**PLAIN), "dueDate": LATER, "expectedDayOfWeek": "Thursday"},
    ),
    "due moved, start written otherwise": (
        PLAIN,
        {"startDate": "2027-07-06T17:00", "dueDate": LATER, "expectedDayOfWeek": "Thursday"},
    ),
    "due removed": (PLAIN, {"dueDate": None}),
    "only date removed": ({"dueDate": DUE}, {"dueDate": None}),
    "due removed, sent back whole": (PLAIN, {**task(**PLAIN), "dueDate": None}),
    "no due, sent back whole": ({"startDate": START, "dueDate": None}, {"dueDate": None}),
    "first due": ({}, {"dueDate": LATER, "expectedDayOfWeek": "Thursday"}),
    "first start": ({}, {"startDate": START}),
    "dates removed": (PLAIN, {"startDate": None, "dueDate": None}),
    "range removed": (RANGE, {"startDate": None, "dueDate": None}),
    "range made one date": (RANGE, {"startDate": DUE}),
}


@pytest.mark.parametrize("stored, given", ONE_DATE.values(), ids=ONE_DATE)
@pytest.mark.parametrize("empty_reply", [False, True])
def test_nothing_is_said_when_nothing_was_lost(stored, given, empty_reply):
    fake = FakeAccount(task(**stored))
    fake.empty_reply = empty_reply
    assert about_dates(update(fake, **given)) == []


@pytest.mark.parametrize("whole", [False, True])
@pytest.mark.parametrize("empty_reply", [False, True])
def test_removing_the_due_date_of_a_range_says_that_its_start_goes_too(whole, empty_reply):
    fake = FakeAccount(task(**RANGE))
    fake.empty_reply = empty_reply
    result = update(fake, **({**task(**RANGE), "dueDate": None} if whole else {"dueDate": None}))
    ((_, body),) = fake.sent
    assert (body["startDate"], body["dueDate"]) == (None, None)
    assert dates(fake) == (None, None)
    (warning,) = about_dates(result)
    assert warning.startswith("startDate:") and START in warning
    assert result.get("outcome") == ("updated" if empty_reply else None)


def test_removing_the_due_date_of_a_plain_task_sends_no_start():
    fake = FakeAccount(task(**PLAIN))
    update(fake, dueDate=None)
    assert (fake.sent[0][1]["startDate"], fake.sent[0][1]["dueDate"]) == (None, None)


def test_a_new_start_beside_a_removed_due_date_is_said_to_be_lost():
    fake = FakeAccount(task(**RANGE))
    result = update(fake, startDate="2027-07-04T08:00:00Z", dueDate=None)
    assert dates(fake) == (None, None)
    assert [w.split(":")[0] for w in about_dates(result)] == ["startDate"]


def test_only_the_start_of_a_task_with_no_due_date_is_left_alone():
    fake = FakeAccount(task(startDate=START, dueDate=None))
    update(fake, title="New", dueDate=None)
    assert dates(fake) == (START, None)


@pytest.mark.parametrize(
    "field, value",
    [("isAllDay", True), ("timeZone", "Asia/Tokyo"), ("repeatFlag", "RRULE:FREQ=DAILY")],
)
def test_another_setting_of_a_range_goes_out_without_its_dates(field, value):
    fake = FakeAccount(task(**RANGE))
    update(fake, **{field: value})
    ((_, body),) = fake.sent
    assert body[field] == value
    assert not {"startDate", "dueDate"} & body.keys()
    assert dates(fake) == (START, DUE)


@pytest.mark.parametrize(
    "given, said",
    [
        ({"dueDate": LATER, "expectedDayOfWeek": "Thursday"}, ["If it applied, startDate"]),
        ({"title": "New"}, []),
        ({"dueDate": None}, ["startDate"]),
    ],
    ids=["moved", "left alone", "removed"],
)
def test_an_update_nobody_saw_names_the_start_it_would_end(given, said):
    fake = FakeAccount(task(**RANGE))
    fake.empty_reply = fake.lost_after_write = True
    result = update(fake, **given)
    assert result["outcome"] == "unconfirmed"
    named = [w for w in result["_verification_warnings"] if START in w]
    assert [w.split(":")[0] for w in named] == said


def test_a_due_date_stored_as_another_moment_is_said():
    fake = FakeAccount(task(**PLAIN))
    fake.echo = {"startDate": DUE, "dueDate": DUE}
    warnings = about_dates(update(fake, dueDate=LATER, expectedDayOfWeek="Thursday"))
    (due,) = [w for w in warnings if w.startswith("dueDate:")]
    assert LATER in due and DUE in due


@pytest.mark.parametrize(
    "wanted, held",
    [
        ({"startDate": START, "dueDate": DUE}, {"startDate": LATER, "dueDate": DUE}),
        ({"startDate": START}, {"startDate": DUE, "dueDate": DUE}),
    ],
    ids=["another start", "no due date asked for"],
)
def test_a_start_changed_for_another_reason_is_not_blamed_on_the_due_date(wanted, held):
    (warning,) = verify_dates(wanted, held)
    assert START in warning and held["startDate"] in warning
    assert "TickTick app" not in warning


# --- create ------------------------------------------------------------------


def test_a_new_task_answered_with_nothing_is_no_error():
    fake = FakeAccount()
    with patch.object(fake.task, "create", return_value=None):
        assert "error" not in run(fake, ticktick_create_task(title="New", start_date=START))


def create(**fields):
    fake = FakeAccount()
    result = run(fake, ticktick_create_task(title="New", **fields))
    return fake, about_dates(result)


@pytest.mark.parametrize("all_day", [True, False, None])
@pytest.mark.parametrize(
    "start, due", [("2027-07-05", "2027-07-08"), ("2027-07-08T09:00", "2027-07-08T17:00")]
)
def test_a_new_range_says_that_only_the_due_date_was_kept(start, due, all_day):
    fake, warnings = create(
        start_date=start, due_date=due, expected_day_of_week="Thursday", all_day=all_day
    )
    sent = fake.sent[0][1]
    assert dates(fake, "new1") == (sent["dueDate"], sent["dueDate"])
    (warning,) = warnings
    assert sent["startDate"] in warning and sent["dueDate"] in warning
    assert "TickTick app" in warning


@pytest.mark.parametrize(
    "given",
    [
        {"start_date": "2027-07-08"},
        {"due_date": "2027-07-08", "expected_day_of_week": "Thursday"},
        {
            "start_date": "2027-07-08T09:00:00+01:00",
            "due_date": "2027-07-08T08:00:00Z",
            "expected_day_of_week": "Thursday",
        },
    ],
    ids=["start", "due", "one moment"],
)
def test_a_new_task_with_one_date_says_nothing_of_it(given):
    assert create(**given)[1] == []
