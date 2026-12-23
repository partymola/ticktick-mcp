"""A task id goes into a request path, so only a plain one is accepted.

``x/../<id>`` is normalised to ``<id>`` on its way out, after the protected-task
check has compared it as written and found no match.
"""

import asyncio
import json
from unittest.mock import MagicMock, patch

import pytest

from ticktick_mcp.tools import task_tools
from ticktick_mcp.tools.task_tools import (
    ticktick_complete_task,
    ticktick_delete_tasks,
    ticktick_make_subtask,
    ticktick_move_task,
    update_task,
)

PROTECTED = "aaaaaaaaaaaaaaaaaaaaaaaa"
OTHER = "bbbbbbbbbbbbbbbbbbbbbbbb"

MUTATIONS = {
    "update": lambda i: update_task({"id": i, "projectId": "p1", "title": "x"}),
    "complete": lambda i: ticktick_complete_task(i),
    "move": lambda i: ticktick_move_task(i, "p2"),
    "delete": lambda i: ticktick_delete_tasks(i, project_id="p1"),
    "delete_in_a_batch": lambda i: ticktick_delete_tasks([OTHER, i], project_id="p1"),
    "make_subtask_child": lambda i: ticktick_make_subtask(OTHER, i),
    "make_subtask_parent": lambda i: ticktick_make_subtask(i, OTHER),
}


@pytest.fixture
def mock_client():
    client = MagicMock()
    client.state = {"tasks": [], "projects": [{"id": "p1", "name": "P"}]}
    with patch(
        "ticktick_mcp.tools.task_tools.TickTickClientSingleton.get_client",
        return_value=client,
    ):
        yield client


@pytest.mark.parametrize("protected", [frozenset(), frozenset({PROTECTED})], ids=["off", "on"])
@pytest.mark.parametrize("name", sorted(MUTATIONS))
@pytest.mark.parametrize(
    "written",
    [
        f"x/../{PROTECTED}",
        f"./{PROTECTED}",
        f"{PROTECTED}/",
        f"{PROTECTED}?a",
        f"{PROTECTED}#a",
        "%61" + PROTECTED[1:],
        f"{OTHER},{OTHER}",
        f"{OTHER}\n",
        "\u0661\u0662\u0663",
        "   ",
    ],
)
def test_an_id_that_is_not_plain_sends_nothing(mock_client, monkeypatch, name, protected, written):
    monkeypatch.setattr(task_tools, "PROTECTED_TASK_IDS", protected)

    result = json.loads(asyncio.run(MUTATIONS[name](written)))

    assert result["status"] == "error"
    assert repr(written) in result["error"]
    assert mock_client.mock_calls == []


def test_a_missing_id_keeps_the_answer_that_says_so(mock_client):
    result = json.loads(asyncio.run(update_task({"id": "", "title": "x"})))
    assert "id is required" in result["error"]


def test_a_plain_id_is_accepted(mock_client):
    mock_client.get_by_id.return_value = {"id": "aB3", "projectId": "p1", "title": "T"}
    asyncio.run(ticktick_delete_tasks("aB3"))
    mock_client.task.delete.assert_called_once()
