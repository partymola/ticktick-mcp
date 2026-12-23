"""``ticktick_update_task`` acts on every field it is given, or says it will not.

A key it does not use would otherwise be dropped, and the reply would read as a
successful update.
"""

import asyncio
import json
from unittest.mock import MagicMock, patch

import pytest

from ticktick_mcp.tools import task_tools
from ticktick_mcp.tools.task_tools import TaskObject, update_task

DUE = "2026-06-22T20:45:00+01:00"  # a Monday
STORED = {
    "id": "t1",
    "projectId": "p1",
    "title": "Fictional",
    "content": "c",
    "status": 0,
    "priority": 0,
    "timeZone": "Europe/London",
    "startDate": "2026-06-15T19:45:00.000+0000",
    "dueDate": "2026-06-15T19:45:00.000+0000",
    "tags": ["work"],
    "etag": "e1",
    "modifiedTime": "2026-06-01T10:00:00.000+0000",
    "createdTime": "2026-05-01T10:00:00.000+0000",
    "creator": 1,
    "deleted": 0,
    "kind": "TEXT",
    "isFloating": False,
    "columnId": "col1",
    "parentId": "parent1",
    "aFieldTickTickAddedLater": 1,
}


@pytest.fixture
def client():
    client = MagicMock()
    client.state = {"tasks": [STORED], "projects": [{"id": "p1", "name": "One"}]}
    client.inbox_id = "inbox1"
    client.get_by_id.side_effect = lambda i, *a, **k: dict(STORED) if i == "t1" else {}
    client.task.update.side_effect = lambda body: body
    with patch(
        "ticktick_mcp.tools.task_tools.TickTickClientSingleton.get_client", return_value=client
    ):
        yield client


def _update(**fields):
    return json.loads(asyncio.run(update_task({"id": "t1", **fields})))


def _sent(client):
    return client.task.update.call_args[0][0]


@pytest.mark.parametrize("key", ["dueDtae", "projectName", "due-date", "minutes"])
def test_an_unknown_key_is_refused_by_name_and_sends_nothing(client, key):
    with patch.object(task_tools, "_forget_completion") as forget:
        result = _update(title="New", status=0, **{key: "x"})

    assert result["status"] == "error"
    assert repr(key) in result["error"]
    assert "'title'" not in result["error"]
    client.task.update.assert_not_called()
    forget.assert_not_called()


def test_the_refusal_names_the_fields_that_can_be_set(client):
    error = _update(nonsense=1)["error"]
    for field in TaskObject.model_fields:
        assert field in error


def test_an_unknown_key_is_refused_on_a_task_that_is_not_in_state(client):
    result = json.loads(asyncio.run(update_task({"id": "t9", "projectId": "p1", "dueDtae": 1})))
    assert "dueDtae" in result["error"]
    client.task.update.assert_not_called()


@pytest.mark.parametrize(
    "snake, value, camel",
    [
        ("project_id", "p1", "projectId"),
        ("start_date", DUE, "startDate"),
        ("time_zone", "Asia/Tokyo", "timeZone"),
        ("all_day", True, "isAllDay"),
        ("is_all_day", True, "isAllDay"),
        ("sort_order", 7, "sortOrder"),
        ("repeat_flag", "RRULE:FREQ=DAILY", "repeatFlag"),
        ("repeat", "RRULE:FREQ=DAILY", "repeatFlag"),
        ("allDay", True, "isAllDay"),
        ("title", "New", "title"),
    ],
)
def test_another_name_for_a_field_sets_that_field(client, snake, value, camel):
    result = _update(**{snake: value})
    assert "error" not in result
    assert _sent(client)[camel] == value
    assert snake == camel or snake not in _sent(client)


@pytest.mark.parametrize(
    "due", [STORED["dueDate"], "2026-06-15T20:45:00+01:00", "2026-06-15T20:45:00"]
)
def test_the_due_date_a_task_already_has_needs_no_weekday(client, due):
    """It is not a date the caller worked out, so there is no mistake to catch."""
    assert "error" not in _update(title="New", dueDate=due)
    client.task.update.assert_called_once()


def test_a_local_due_date_is_read_in_the_zone_sent_with_it(client):
    """20:45 is the stored time in London, and another moment in Tokyo."""
    result = _update(dueDate="2026-06-15T20:45:00", timeZone="Asia/Tokyo")
    assert "expectedDayOfWeek is missing" in result["error"]


def test_a_weekday_that_is_given_is_still_checked(client):
    result = _update(dueDate=STORED["dueDate"], expectedDayOfWeek="Friday")
    assert "falls on Monday" in result["error"]
    client.task.update.assert_not_called()


@pytest.mark.parametrize("stored", ["whenever", None])
def test_a_due_date_a_task_does_not_plainly_have_needs_its_weekday(client, stored):
    client.get_by_id.side_effect = lambda i, *a, **k: {**STORED, "dueDate": stored}
    assert "expectedDayOfWeek is missing" in _update(dueDate=DUE)["error"]
    assert "expectedDayOfWeek is missing" in _update(dueDate="")["error"]


def test_a_snake_case_due_date_is_checked_against_its_weekday(client):
    assert "falls on Monday" in _update(due_date=DUE, expected_day_of_week="Friday")["error"]
    assert "expectedDayOfWeek is missing" in _update(due_date=DUE)["error"]
    client.task.update.assert_not_called()

    _update(due_date=DUE, expected_day_of_week="Monday")
    assert _sent(client)["dueDate"] == DUE


@pytest.mark.parametrize(
    "both",
    [
        {"isAllDay": True, "all_day": False},
        {"all_day": False, "isAllDay": True},
        {"all_day": True, "is_all_day": False},
        {"isAllDay": True, "allDay": False},
        {"repeat": "RRULE:FREQ=DAILY", "repeatFlag": "RRULE:FREQ=WEEKLY"},
    ],
)
def test_one_field_given_under_two_names_is_refused(client, both):
    error = _update(**both)["error"]
    assert "Unrecognised or repeated" in error
    assert [name for name in both if repr(name) in error]
    client.task.update.assert_not_called()


def test_a_whole_fetched_task_can_be_sent_back(client):
    """Fields this server has never heard of included: the stored task has them."""
    result = json.loads(asyncio.run(update_task({**STORED, "title": "New"})))
    assert result["title"] == "New"
    assert "_verification_warnings" not in result
    assert not {"etag", "kind", "columnId", "aFieldTickTickAddedLater"} & _sent(client).keys()


def test_a_whole_completed_task_can_be_sent_back(client):
    """It is not in local state, so there is no stored copy to recognise its
    fields by."""
    done = {k: v for k, v in STORED.items() if k != "aFieldTickTickAddedLater"} | {
        "id": "t9",
        "status": 0,
        "completedTime": "2026-06-02T10:00:00.000+0000",
        "completedUserId": 1,
        "repeatTaskId": "t8",
        "repeatFirstDate": "2026-06-01T10:00:00.000+0000",
        "exDate": [],
        "childIds": [],
        "progress": 0,
        "commentCount": 1,
        "pinnedTime": "2026-05-02T10:00:00.000+0000",
        "attachments": [{"id": "a1"}],
        "expectedDayOfWeek": "Monday",
    }
    del done["parentId"]
    result = json.loads(asyncio.run(update_task(done)))
    assert "error" not in result
    assert "_verification_warnings" not in result
    client.task.update.assert_called_once()


@pytest.mark.parametrize("protected", [frozenset(), frozenset({"kid"})])
def test_a_null_project_leaves_the_task_where_it_is(client, monkeypatch, protected):
    """A model filling in optional keys writes null for unset."""
    client.state["tasks"] = [STORED, {"id": "kid", "projectId": "p1", "parentId": "t1"}]
    monkeypatch.setattr(task_tools, "PROTECTED_TASK_IDS", protected)
    assert _update(title="New", projectId=None)["title"] == "New"
    assert _sent(client)["projectId"] == "p1"


def test_a_null_project_does_not_route_a_task_that_is_not_listed(client):
    result = json.loads(asyncio.run(update_task({"id": "t9", "projectId": None, "status": 0})))
    assert result["outcome"] == "needs_project_id"


@pytest.mark.parametrize("field, value", [("parentId", "zz"), ("deleted", 1)])
def test_a_field_that_would_act_is_reported_without_a_stored_copy(client, field, value):
    """Nesting and deleting are things to ask for, so a caller is told they did
    not happen even where there is nothing to compare the value with."""
    call = update_task({"id": "t9", "projectId": "p1", "title": "New", field: value})
    result = json.loads(asyncio.run(call))
    assert [w for w in result["_verification_warnings"] if w.startswith(f"{field}:")]


def test_a_task_as_these_tools_return_it_can_be_sent_back(client):
    result = _update(title="New", contentPreview="c", outcome="updated", _verification_warnings=[])
    assert "error" not in result
    assert "_verification_warnings" not in result


@pytest.mark.parametrize(
    "field, value",
    [("parentId", "zz"), ("parentId", None), ("kind", "NOTE"), ("reminder", "x"), ("deleted", 1)],
)
def test_changing_a_field_this_tool_cannot_set_is_reported(client, field, value):
    result = _update(title="New", **{field: value})
    assert result["title"] == "New"
    assert [w for w in result["_verification_warnings"] if w.startswith(f"{field}:")]


def test_an_empty_read_only_field_the_task_lacks_is_no_change(client):
    result = _update(title="New", childIds=[], reminder="", assignee=None)
    assert "_verification_warnings" not in result


def test_an_older_copys_bookkeeping_is_not_reported(client):
    result = _update(title="New", etag="old", modifiedTime="2020-01-01T00:00:00.000+0000")
    assert "_verification_warnings" not in result
