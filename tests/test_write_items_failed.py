"""TickTick can answer a batch with 200 and refuse some of what is in it.

Only what was done is reported as done, and only a good sync is evidence of
what became of an item the reply does not name.
"""

import asyncio
import json
from unittest.mock import patch

import pytest
import requests

from ticktick_mcp.tools.task_tools import (
    ticktick_delete_tasks,
    ticktick_get_by_id,
    ticktick_make_subtask,
    ticktick_move_task,
)

from .fake_account import FakeAccount, task

WHY = "TASK_NOT_FOUND"


def account(*tasks, errors, lost=False):
    fake = FakeAccount(*tasks)
    fake.item_errors = errors
    fake.lost_after_write = lost
    return fake


def run(fake, call):
    with patch(
        "ticktick_mcp.tools.task_tools.TickTickClientSingleton.get_client", return_value=fake
    ):
        return json.loads(asyncio.run(call))


# --- delete ------------------------------------------------------------------


@pytest.mark.parametrize("lost", [False, True])
def test_only_what_was_deleted_is_listed_as_deleted(lost):
    fake = account(task(), task("t2"), errors={"t2": WHY}, lost=lost)
    result = run(fake, ticktick_delete_tasks(["t1", "t2"]))
    assert result["status"] == "partial"
    assert (result["tasks_deleted_ids"], result["deleted_count"]) == (["t1"], 1)
    assert (result["failed_ids"], result["errors"]) == (["t2"], {"t2": WHY})
    assert "unknown_ids" not in result
    assert ("could not be read back" in result.get("warnings", "")) is lost
    assert "Do not send it again" not in result.get("warnings", "")
    assert list(fake.server) == ["t2"]


@pytest.mark.parametrize("task_ids", ["t1", ["t1"]])
def test_nothing_deleted_is_an_error(task_ids):
    result = run(account(task(), errors={"t1": WHY}), ticktick_delete_tasks(task_ids))
    assert (result["status"], result["deleted_count"]) == ("error", 0)
    assert WHY in result["error"]


@pytest.mark.parametrize("lost", [False, True])
def test_the_subtasks_of_a_task_that_stayed_are_not_listed(lost):
    family = [task(), task("t2", parentId="t1"), task("t3"), task("t4", parentId="t3")]
    fake = account(*family, errors={"t1": WHY}, lost=lost)
    result = run(fake, ticktick_delete_tasks(["t1", "t3"]))
    assert result["tasks_deleted_ids"] == ["t3"]
    assert [s["id"] for s in result["subtasks_deleted"]] == ["t4"]


def test_a_subtask_that_was_refused_is_not_listed_as_deleted():
    fake = account(task(), task("t2", parentId="t1"), errors={"t2": WHY})
    result = run(fake, ticktick_delete_tasks(["t1"]))
    assert result["tasks_deleted_ids"] == ["t1"]
    assert result["failed_ids"] == ["t2"]
    assert "subtasks_deleted" not in result


@pytest.mark.parametrize("errors", [{"elsewhere": WHY}, {"t2": WHY, "elsewhere": WHY}, [WHY]])
def test_an_error_that_names_no_task_is_settled_by_looking(errors):
    """t1 went and t2 stayed, which the reply does not say for both."""
    fake = account(task(), task("t2"), errors=errors)
    fake.left_alone = ("t2",)
    result = run(fake, ticktick_delete_tasks(["t1", "t2"]))
    assert result["status"] == "partial"
    assert (result["tasks_deleted_ids"], result["failed_ids"]) == (["t1"], ["t2"])
    assert "unknown_ids" not in result


def test_a_task_that_was_not_listed_before_proves_nothing_by_being_absent():
    """A completed task is never in the list, deleted or not."""
    fake = account(task(status=2), errors={"elsewhere": WHY})
    result = run(fake, ticktick_delete_tasks(["t1"], project_id="p1"))
    assert (result["status"], result["tasks_deleted_ids"]) == ("error", [])
    assert result["unknown_ids"] == ["t1"]
    assert "ticktick_get_by_id" not in result["error"]
    assert "TickTick app" in result["error"]


def test_an_unknown_delete_is_checked_only_where_looking_can_tell():
    """A completed task reads back empty whether or not it was deleted."""
    fake = account(task(), task("t2", status=2), errors={})
    fake.write_error = requests.ReadTimeout("Read timed out.")
    error = run(fake, ticktick_delete_tasks(["t1", "t2"], project_id="p1"))["error"]
    can, cannot = error.split("means it was deleted)")
    assert "Read t1 with ticktick_get_by_id" in can and "t2" not in can
    assert "t2" in cannot and "t1" not in cannot
    assert "TickTick app" in cannot

    fake = account(task("t2", status=2), errors={})
    fake.write_error = requests.ReadTimeout("Read timed out.")
    error = run(fake, ticktick_delete_tasks("t2", project_id="p1"))["error"]
    assert "ticktick_get_by_id" not in error
    assert "TickTick app before trying again" in error


@pytest.mark.parametrize("errors", [{"elsewhere": WHY}, [WHY]])
def test_without_a_good_sync_nothing_unnamed_is_claimed(errors):
    """The subtask is not one the caller asked about."""
    family = [task(), task("t2"), task("t3", parentId="t1")]
    fake = account(*family, errors=errors, lost=True)
    result = run(fake, ticktick_delete_tasks(["t1", "t2"]))
    assert (result["status"], result["tasks_deleted_ids"]) == ("error", [])
    assert result["unknown_ids"] == ["t1", "t2"]
    assert "subtasks_deleted" not in result
    assert "ticktick_get_by_id" in result["error"]
    assert "TickTick app" not in result["error"]


# --- move and make_subtask ---------------------------------------------------

ONE_TASK = {
    "move": lambda: ticktick_move_task("t1", "p2"),
    "make_subtask": lambda: ticktick_make_subtask("t2", "t1"),
}


@pytest.mark.parametrize("name", sorted(ONE_TASK))
@pytest.mark.parametrize("named, outcome", [("t1", "refused"), ("elsewhere", "unknown")])
def test_a_refused_move_or_nesting_is_an_error(name, named, outcome):
    result = run(account(task(), task("t2"), errors={named: WHY}), ONE_TASK[name]())
    assert (result["status"], result["outcome"]) == ("error", outcome)
    assert (result["failed_ids"], result["errors"]) == ([named], {named: WHY})
    assert WHY in result["error"]
    assert ("ticktick_get_by_id" in result["error"]) is (outcome == "unknown")


@pytest.mark.parametrize(
    "call", [*ONE_TASK.values(), lambda: ticktick_delete_tasks(["t1"])], ids=[*ONE_TASK, "delete"]
)
def test_the_next_read_refreshes_when_the_sync_failed_too(call):
    fake = account(task(), task("t2"), errors={"t1": WHY}, lost=True)
    run(fake, call())
    synced = fake.calls["sync"]
    run(fake, ticktick_get_by_id("t1"))
    assert fake.calls["sync"] == synced + 1
