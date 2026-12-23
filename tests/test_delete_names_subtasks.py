"""Deleting a task deletes its subtasks, so the reply names them."""

import asyncio
import json
from unittest.mock import MagicMock, patch

import pytest

from ticktick_mcp.tools import task_tools
from ticktick_mcp.tools.task_tools import ticktick_delete_tasks


def _task(task_id, parent=None, children=None):
    task = {"id": task_id, "projectId": "p1", "title": f"Fictional {task_id}"}
    if parent:
        task["parentId"] = parent
    if children:
        task["childIds"] = children
    return task


def _delete(tasks, ids, **kwargs):
    client = MagicMock()
    client.state = {"tasks": list(tasks), "projects": [{"id": "p1", "name": "One"}]}
    client.get_by_id.side_effect = lambda i, *a, **k: next(
        (t for t in client.state["tasks"] if t["id"] == i), {}
    )

    def delete(payload):
        # ticktick-py syncs before returning, which drops the deleted tasks.
        client.state["tasks"] = []
        return payload

    client.task.delete.side_effect = delete
    with patch(
        "ticktick_mcp.tools.task_tools.TickTickClientSingleton.get_client", return_value=client
    ):
        reply = json.loads(asyncio.run(ticktick_delete_tasks(ids, **kwargs)))
    assert reply["status"] == "success"
    return reply


@pytest.fixture(autouse=True)
def _nothing_protected(monkeypatch):
    monkeypatch.setattr(task_tools, "PROTECTED_TASK_IDS", frozenset())


def test_every_level_of_subtask_is_named():
    tasks = [_task("par"), _task("kid", "par"), _task("grandkid", "kid"), _task("bystander")]

    reply = _delete(tasks, "par")

    assert reply["tasks_deleted_ids"] == ["par"]
    assert reply["deleted_count"] == 1
    assert reply["subtasks_deleted"] == [
        {"id": "kid", "title": "Fictional kid"},
        {"id": "grandkid", "title": "Fictional grandkid"},
    ]


def test_a_subtask_only_its_parent_lists_is_named_by_id():
    """A completed subtask is not in local state, so there is no title to give."""
    reply = _delete([_task("par", children=["done1"])], "par")
    assert reply["subtasks_deleted"] == [{"id": "done1"}]


def test_a_subtask_named_in_the_call_is_not_listed_twice():
    tasks = [_task("par"), _task("kid", "par"), _task("grandkid", "kid")]

    reply = _delete(tasks, ["par", "kid"])

    assert reply["tasks_deleted_ids"] == ["par", "kid"]
    assert [s["id"] for s in reply["subtasks_deleted"]] == ["grandkid"]


def test_subtasks_of_a_task_that_is_not_deleted_are_not_listed():
    orphan = _task("kid", "missing1")
    reply = _delete([_task("t1"), orphan], ["t1", "missing1"])
    assert reply["tasks_deleted_ids"] == ["t1"]
    assert "subtasks_deleted" not in reply


def test_a_parent_deleted_by_project_id_still_names_its_subtasks():
    reply = _delete([_task("kid", "done1")], "done1", project_id="p1")
    assert [s["id"] for s in reply["subtasks_deleted"]] == ["kid"]


def test_a_task_without_subtasks_has_no_such_key():
    assert "subtasks_deleted" not in _delete([_task("t1")], "t1")


def test_a_parent_child_cycle_ends_and_names_each_once():
    tasks = [_task("a1", "b1"), _task("b1", "a1")]
    assert [s["id"] for s in _delete(tasks, "a1")["subtasks_deleted"]] == ["b1"]

    client = MagicMock()
    client.state = {"tasks": tasks}
    assert task_tools._descendants(client, "a1") == ["b1"]


def test_the_description_says_so_first():
    """It is what a model reads before calling."""
    summary = " ".join(ticktick_delete_tasks.__doc__.split("Args:")[0].split())
    assert "every subtask beneath" in summary
