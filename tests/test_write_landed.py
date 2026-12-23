"""A write TickTick accepted is reported as made, even if the sync after it fails.

Calling it an error invites a second one: two tasks, or an occurrence skipped.
"""

import asyncio
import json
from unittest.mock import patch

import pytest

from ticktick_mcp.completion_db import is_processed
from ticktick_mcp.tools.task_tools import (
    ticktick_complete_task,
    ticktick_create_task,
    ticktick_delete_tasks,
    ticktick_get_by_id,
    ticktick_make_subtask,
    ticktick_move_task,
    update_task,
)

from .fake_account import FakeAccount, task

REMINDER = "TRIGGER:-PT30M"


def account(*tasks, lost=True):
    fake = FakeAccount(*tasks)
    fake.lost_after_write = lost
    return fake


def run(fake, call):
    with patch(
        "ticktick_mcp.tools.task_tools.TickTickClientSingleton.get_client", return_value=fake
    ):
        return json.loads(asyncio.run(call))


WRITES = {
    "create": lambda: ticktick_create_task(title="New", project_id="p1"),
    "update": lambda: update_task({"id": "t1", "title": "New"}),
    "complete": lambda: ticktick_complete_task("t1"),
    "delete": lambda: ticktick_delete_tasks(["t1"]),
    "move": lambda: ticktick_move_task("t1", "p2"),
    "make_subtask": lambda: ticktick_make_subtask("t2", "t1"),
}


def _warnings(result):
    given = result.get("_verification_warnings") or result.get("warnings") or []
    return given if isinstance(given, str) else " ".join(given)


@pytest.mark.parametrize("name", sorted(WRITES))
def test_a_write_that_landed_is_not_an_error(name):
    fake = account(task(), task("t2"))
    result = run(fake, WRITES[name]())
    assert "error" not in result
    assert result.get("status") != "error"
    assert "Do not send it again" in _warnings(result)
    assert len(fake.sent) == 1


@pytest.mark.parametrize("name", sorted(WRITES))
def test_a_write_that_was_read_back_says_nothing_about_sending_it_again(name):
    result = run(account(task(), task("t2"), lost=False), WRITES[name]())
    assert "Do not send it again" not in _warnings(result)


@pytest.mark.parametrize("name", sorted(WRITES))
def test_the_next_read_refreshes(name):
    """The sync before the write opened a window that no longer holds."""
    fake = account(task(), task("t2"))
    run(fake, ticktick_get_by_id("t1"))
    run(fake, WRITES[name]())
    fake.lost_after_write = False
    synced = fake.calls["sync"]
    run(fake, ticktick_get_by_id("t1"))
    assert fake.calls["sync"] == synced + 1


def test_a_created_task_comes_back_with_its_id():
    result = run(account(), WRITES["create"]())
    assert (result["id"], result["title"]) == ("new1", "New")


def test_an_update_comes_back_as_it_landed():
    fake = account(task(priority=3))
    assert run(fake, WRITES["update"]())["title"] == "New"
    assert fake.server["t1"]["title"] == "New"


def test_reminders_are_not_cleared_from_an_old_copy():
    """Clearing them sends the whole task as last read, which would undo the
    title this same update changed."""
    fake = account(task(reminders=[REMINDER]))
    result = run(fake, update_task({"id": "t1", "title": "New", "reminders": []}))
    assert len(fake.sent) == 1
    assert fake.server["t1"]["title"] == "New"
    assert "reminders: not removed" in _warnings(result)


@pytest.mark.parametrize("empty_reply", [True, False])
def test_a_task_with_no_reminders_has_none_left_to_remove(empty_reply):
    fake = account(task())
    fake.empty_reply = empty_reply
    result = run(fake, update_task({"id": "t1", "title": "New", "reminders": []}))
    assert "reminders" not in _warnings(result)


def test_reminders_nobody_asked_to_remove_are_not_mentioned():
    result = run(account(task(reminders=[REMINDER])), WRITES["update"]())
    assert "reminders" not in _warnings(result)


def test_an_update_keeps_its_other_warnings():
    """What TickTick echoed can be checked without a read-back."""
    fake = account(task(kind="TEXT"))
    fake.echo = {"title": "Task t1"}
    result = run(fake, update_task({"id": "t1", "title": "New", "kind": "NOTE"}))
    assert "title: sent 'New'" in _warnings(result)
    assert "kind: not changed" in _warnings(result)


def test_reminders_of_a_task_not_in_the_list_may_be_left():
    """A completed task cannot be read here, so what it holds is not known."""
    fake = account(task(status=2, reminders=[REMINDER]))
    result = run(fake, update_task({"id": "t1", "projectId": "p1", "reminders": []}))
    assert "reminders: not removed" in _warnings(result)


def test_an_empty_reply_that_cannot_be_read_back_is_unconfirmed():
    """TickTick answers with nothing both when an update applied and when it
    did not, so neither is claimed and nothing old is shown as the task."""
    fake = account(task(reminders=[REMINDER]))
    fake.empty_reply = True
    result = run(fake, update_task({"id": "t1", "title": "New", "reminders": []}))
    assert result["outcome"] == "unconfirmed"
    assert "title" not in result
    assert "ticktick_get_by_id" in _warnings(result)
    assert "accepted" not in _warnings(result)
    assert "reminders: not removed" in _warnings(result)
    assert "error" not in result


@pytest.mark.parametrize("took", [True, False])
def test_a_completion_that_was_not_seen_is_not_recorded(took):
    """TickTick's empty answer to a completion does not show whether it took. A
    record of one that did not would hide the real one from the queue later."""
    fake = account(task())
    if not took:
        fake.http_post = lambda url, **kwargs: fake.sent.append(url) or ""
    result = run(fake, WRITES["complete"]())
    assert result["outcome"] == "completed"
    assert "completion_recorded" not in result
    assert not is_processed("t1")


def test_a_completed_recurring_task_gives_no_next_occurrence():
    fake = account(task(repeatFlag="RRULE:FREQ=DAILY", dueDate="2026-06-15T09:00:00.000+0000"))
    result = run(fake, WRITES["complete"]())
    assert result["outcome"] == "completed"
    assert not {"next_occurrence_id", "dueDate", "completion_recorded"} & result.keys()
    assert not is_processed("t1")


def test_a_moved_task_shows_the_list_it_moved_to():
    result = run(account(task()), WRITES["move"]())
    assert (result["id"], result["projectId"]) == ("t1", "p2")


def test_a_nested_task_shows_no_parent_as_it_was():
    result = run(account(task(), task("t2")), WRITES["make_subtask"]())
    assert result["status"] == "success"
    assert "updated_parent_task" not in result


def test_a_deleted_task_is_counted():
    result = run(account(task(), task("t2", parentId="t1")), WRITES["delete"]())
    assert (result["status"], result["tasks_deleted_ids"]) == ("success", ["t1"])
    assert result["subtasks_deleted"] == [{"id": "t2", "title": "Task t2"}]
