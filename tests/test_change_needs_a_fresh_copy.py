"""A change is built on the task as it stands, so without a fresh copy it is refused.

Sending it anyway posts back old fields over an edit made elsewhere, moves a
task out of the wrong list, or completes an occurrence already completed.
"""

import asyncio
import json
from unittest.mock import MagicMock, patch

import pytest

from ticktick_mcp.client import TickTickHTTPError
from ticktick_mcp.tools import task_tools
from ticktick_mcp.tools.task_tools import (
    ticktick_complete_task,
    ticktick_create_task,
    ticktick_delete_tasks,
    ticktick_make_subtask,
    ticktick_move_task,
    ticktick_sync,
    update_task,
)

CHANGES = {
    "update": lambda: update_task({"id": "t1", "title": "New", "status": 0}),
    "complete": lambda: ticktick_complete_task("t1"),
    "delete": lambda: ticktick_delete_tasks(["t1"], project_id="p1"),
    "move": lambda: ticktick_move_task("t1", "p2"),
    "make_subtask": lambda: ticktick_make_subtask("t2", "t1"),
}


@pytest.fixture
def client():
    tasks = [{"id": i, "projectId": "p1", "title": "T", "status": 0} for i in ("t1", "t2")]
    client = MagicMock()
    client.state = {"tasks": tasks, "projects": [{"id": "p1", "name": "One"}], "tags": []}
    client.inbox_id = "inbox1"
    client.get_by_id.side_effect = lambda i, *a, **k: next((t for t in tasks if t["id"] == i), {})
    client.sync.side_effect = RuntimeError("Could Not Complete Request (HTTP 401)")
    with patch(
        "ticktick_mcp.tools.task_tools.TickTickClientSingleton.get_client", return_value=client
    ):
        yield client


@pytest.mark.parametrize("protected", [frozenset(), frozenset({"t9"})], ids=["off", "on"])
@pytest.mark.parametrize("name", sorted(CHANGES))
def test_a_change_without_a_fresh_copy_sends_nothing(client, monkeypatch, name, protected):
    monkeypatch.setattr(task_tools, "PROTECTED_TASK_IDS", protected)
    with patch.object(task_tools, "_forget_completion") as forget:
        result = json.loads(asyncio.run(CHANGES[name]()))

    assert result["status"] == "error"
    assert result["outcome"] == "not_sent"
    assert "Nothing was sent" in result["error"]
    assert client.task.mock_calls == []
    forget.assert_not_called()
    assert client.sync.call_count == 1


def test_the_refusal_says_why_and_what_to_do(client):
    """The v2 session can end while the server runs, and only a restart signs
    in again."""
    error = json.loads(asyncio.run(CHANGES["complete"]()))["error"]
    assert "HTTP 401" in error
    assert "restart the server" in error
    assert "ticktick-mcp auth" in error
    assert "wait a few minutes" not in error


@pytest.mark.parametrize("name", [*sorted(CHANGES), "create"])
def test_a_refusal_over_a_rate_limit_says_to_wait(client, name):
    """Judged by the status the error carries, as a message may hold any digits."""
    calls = {**CHANGES, "create": lambda: ticktick_create_task(title="New", project_id="New")}
    client.sync.side_effect = TickTickHTTPError("Could Not Complete Request", status=429)
    error = json.loads(asyncio.run(calls[name]()))["error"]
    assert "wait a few minutes before trying again" in error
    assert "Try again in a moment" not in error


def test_a_sync_that_failed_says_why(client):
    detail = json.loads(asyncio.run(ticktick_sync()))["detail"]
    assert "HTTP 401" in detail
    client.sync.side_effect = TickTickHTTPError("Could Not Complete Request", status=429)
    assert "wait a few minutes" in json.loads(asyncio.run(ticktick_sync()))["detail"]


def test_a_new_task_needs_no_copy(client):
    client.task.builder.side_effect = lambda **fields: fields
    client.task.create.side_effect = lambda task: {"id": "new1", "projectId": "p1", **task}
    result = json.loads(asyncio.run(ticktick_create_task(title="New", project_id="p1")))
    assert result["id"] == "new1"
    client.sync.assert_not_called()


@pytest.mark.parametrize("project", ["Shopping", "aaaaaaaaaaaaaaaaaaaaaaaa"])
def test_a_new_task_in_a_project_that_cannot_be_looked_up_is_not_sent(client, project):
    """Sent on, the name would reach TickTick as if it were an id."""
    result = json.loads(asyncio.run(ticktick_create_task(title="New", project_id=project)))
    assert (result["status"], result["outcome"]) == ("error", "not_sent")
    assert repr(project) in result["error"]
    assert "Nothing was sent" in result["error"]
    assert "HTTP 401" in result["error"]
    assert client.task.mock_calls == []


@pytest.mark.parametrize("project", [None, "One", "p1", "Inbox"])
def test_a_new_task_in_a_project_already_known_is_sent(client, project):
    client.task.builder.side_effect = lambda **fields: fields
    client.task.create.side_effect = lambda task: {"id": "new1", "projectId": "p1", **task}
    result = json.loads(asyncio.run(ticktick_create_task(title="New", project_id=project)))
    assert result["id"] == "new1"


def test_a_project_a_good_sync_does_not_hold_is_still_passed_on(client):
    """What that means is for TickTick to say."""
    client.sync.side_effect = None
    client.task.builder.side_effect = lambda **fields: fields
    client.task.create.side_effect = lambda task: {"id": "new1", **task}
    result = json.loads(asyncio.run(ticktick_create_task(title="New", project_id="Shopping")))
    assert result["projectId"] == "Shopping"
