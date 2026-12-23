"""A tag is found however it is written, and one the account lacks is refused.

TickTick shows a tag's ``label`` ("Work") and stores its lowercase ``name``
("work") on each task, so the name a user reads is not the one a task carries.
"""

import asyncio
import json
import time
from unittest.mock import MagicMock, patch

import pytest

from ticktick_mcp import freshness
from ticktick_mcp.tools.filter_tools import ticktick_filter_tasks

WORK = {"name": "work", "label": "Work"}
CAFE = {"name": "caf\u00e9", "label": "Caf\u00e9"}
RENAMED = {"name": "deep-work", "label": "Deep Work"}


def _client(*tags):
    client = MagicMock()
    client.time_zone = "Europe/London"
    client.state = {"projects": [], "tasks": [], "tags": list(tags)}
    return client


def _filter(client, tag, tasks=()):
    with (
        patch(
            "ticktick_mcp.tools.filter_tools.TickTickClientSingleton.get_client",
            return_value=client,
        ),
        patch(
            "ticktick_mcp.tools.filter_tools._get_all_tasks_from_ticktick",
            return_value=list(tasks),
        ),
    ):
        return json.loads(asyncio.run(ticktick_filter_tasks({"tag_label": tag})))


def _tagged(tag):
    return [{"id": "t1", "status": 0, "tags": [tag]}, {"id": "t2", "status": 0, "tags": ["other"]}]


@pytest.mark.parametrize(
    "asked, stored",
    [
        ("Work", "work"),
        ("work", "work"),
        ("WORK", "work"),
        ("work", "Work"),
        ("cafe\u0301", "caf\u00e9"),
        ("deep work", "deep-work"),
        ("deep-work", "deep-work"),
    ],
)
def test_a_tag_is_found_however_it_is_written(asked, stored):
    result = _filter(_client(WORK, CAFE, RENAMED), asked, _tagged(stored))
    assert [t["id"] for t in result] == ["t1"]


def test_a_tag_no_task_carries_is_an_empty_list():
    assert _filter(_client(WORK), "Work", _tagged("unrelated")) == []


def test_a_tag_only_a_task_carries_is_not_denied():
    """An open task holding it is evidence the tag list alone would miss."""
    client = _client()
    client.state["tasks"] = [{"id": "t0", "tags": None}, *_tagged("work")]
    assert [t["id"] for t in _filter(client, "Work", _tagged("work"))] == ["t1"]


def test_an_unknown_tag_is_refused_by_name():
    result = _filter(_client(WORK), "wrok", _tagged("work"))
    assert result["status"] == "error"
    assert "wrok" in result["error"]
    assert "tags" in result["error"]
    assert "outcome" not in result


def test_a_tag_made_since_the_last_sync_is_found_before_it_is_refused():
    """The throttle is warm, so only a forced refresh reaches the new tag."""
    client = _client()
    client.sync.side_effect = lambda: client.state.update(tags=[WORK])
    freshness._last_sync_monotonic = time.monotonic()

    result = _filter(client, "Work", _tagged("work"))

    assert [t["id"] for t in result] == ["t1"]


def test_a_known_tag_costs_no_refresh_of_its_own():
    client = _client(WORK)
    freshness._last_sync_monotonic = time.monotonic()

    _filter(client, "Work")

    client.sync.assert_not_called()


def test_a_tag_list_that_could_not_be_refreshed_does_not_deny_the_tag():
    client = _client()
    client.sync.side_effect = RuntimeError("network down")

    result = _filter(client, "Work")

    assert result["status"] == "error"
    assert result["outcome"] == "tag_list_unverifiable"


def test_a_list_from_a_refresh_that_then_failed_is_not_an_answer():
    """Only a refresh that finished supports an answer about the account."""
    client = _client()

    def half_sync():
        client.state["tags"] = [WORK]
        raise RuntimeError("died partway")

    client.sync.side_effect = half_sync

    assert _filter(client, "Work")["outcome"] == "tag_list_unverifiable"


@pytest.mark.parametrize("unreadable", [None, "junk", []])
def test_a_state_that_cannot_be_read_is_not_a_missing_tag(unreadable):
    client = _client()
    client.state = unreadable
    assert _filter(client, "Work")["outcome"] == "tag_list_unverifiable"


@pytest.mark.parametrize("record", [{"name": "x"}, {"name": "x", "label": None}])
def test_a_tag_with_no_label_does_not_answer_to_the_word_none(record):
    assert "No tag matches 'None'" in _filter(_client(record), "None")["error"]


def test_a_name_wins_over_another_tags_label():
    """The other tag comes first in the list, so order cannot decide it."""
    client = _client({"name": "archive", "label": "Work"}, WORK)
    assert [t["id"] for t in _filter(client, "work", _tagged("work"))] == ["t1"]


def test_a_tag_record_with_no_name_is_skipped():
    nameless = {"label": None}, "junk", {"name": 7, "label": "Deep Work"}, {"label": "Deep Work"}
    client = _client(*nameless, RENAMED)
    assert [t["id"] for t in _filter(client, "Deep Work", _tagged("deep-work"))] == ["t1"]
