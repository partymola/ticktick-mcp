"""A read served from a copy that could not be refreshed says that it is one.

Without a word, an old answer and a current one look the same, and "not in the
list" is taken for "does not exist".
"""

import asyncio
import json
from unittest.mock import patch

import pytest

from ticktick_mcp.compact import DEFAULT_CHAR_BUDGET, render_task_list
from ticktick_mcp.tools.filter_tools import ticktick_filter_tasks
from ticktick_mcp.tools.task_tools import (
    ticktick_create_task,
    ticktick_get_all,
    ticktick_get_by_id,
    ticktick_get_tasks_from_project,
    update_task,
)

from .fake_account import FakeAccount, task

LISTS = {
    "project": lambda **k: ticktick_get_tasks_from_project("p1", **k),
    "filter": lambda **k: ticktick_filter_tasks({"status": "uncompleted"}, **k),
}


def run(fake, call):
    with (
        patch(
            "ticktick_mcp.tools.task_tools.TickTickClientSingleton.get_client", return_value=fake
        ),
        patch(
            "ticktick_mcp.tools.filter_tools.TickTickClientSingleton.get_client", return_value=fake
        ),
        patch("ticktick_mcp.helpers.TickTickClientSingleton.get_client", return_value=fake),
    ):
        return json.loads(asyncio.run(call))


@pytest.fixture
def stale():
    fake = FakeAccount(task(), task("t2"))
    fake.lost_after_write = True
    fake.sent.append("a write, so every sync now fails")
    return fake


@pytest.mark.parametrize("detail", ["compact", "full"])
@pytest.mark.parametrize("name", sorted(LISTS))
def test_a_list_ends_with_a_note(stale, name, detail):
    *tasks, note = run(stale, LISTS[name](detail=detail))
    assert [t["id"] for t in tasks] == ["t1", "t2"]
    assert list(note) == ["_stale_note"]
    assert "HTTP 429" in note["_stale_note"]


@pytest.mark.parametrize("name", sorted(LISTS))
def test_an_empty_list_has_the_note_too(stale, name):
    """This is where it matters most: nothing found reads as nothing there."""
    stale.state["tasks"] = []
    assert [list(entry) for entry in run(stale, LISTS[name]())] == [["_stale_note"]]


@pytest.mark.parametrize("detail", ["compact", "full"])
@pytest.mark.parametrize("name", sorted(LISTS))
def test_a_fresh_list_has_no_note(name, detail):
    listed = run(FakeAccount(task(), task("t2")), LISTS[name](detail=detail))
    assert [t["id"] for t in listed] == ["t1", "t2"]


def test_completed_tasks_are_fetched_live_and_need_no_note(stale):
    stale.http_get = lambda url, **kwargs: []
    criteria = {"status": "completed", "completion_start_date": "2026-06-01"}
    assert run(stale, ticktick_filter_tasks(criteria)) == []


@pytest.mark.parametrize("task_count", [1, 400])
def test_the_note_is_counted_in_the_budget_and_comes_last(task_count):
    tasks = [task(f"t{n}", content="x" * 200) for n in range(task_count)]
    # Longer than the room kept for the truncation note, so only counting it fits it.
    rendered = render_task_list(tasks, stale_note="old " * 500)
    assert len(rendered) <= DEFAULT_CHAR_BUDGET
    assert list(json.loads(rendered)[-1]) == ["_stale_note"]
    assert ("_truncation_note" in rendered) is (task_count == 400)


def test_a_list_the_note_takes_over_the_budget_is_truncated():
    tasks = [task("t1"), task("t2")]
    budget = len(render_task_list(tasks))
    rendered = render_task_list(tasks, char_budget=budget, stale_note="old")
    assert "_truncation_note" in rendered


def test_a_project_missing_from_an_old_copy_is_not_called_missing(stale):
    error = run(stale, ticktick_get_tasks_from_project("p9"))["error"]
    assert "earlier copy" in error


def test_a_project_missing_from_a_fresh_copy_is_plainly_missing():
    error = run(FakeAccount(), ticktick_get_tasks_from_project("p9"))["error"]
    assert "earlier copy" not in error


def test_a_task_read_from_an_old_copy_has_the_note(stale):
    result = run(stale, ticktick_get_by_id("t1"))
    assert result["title"] == "Task t1"
    assert "earlier copy" in result["_stale_note"]
    assert "_stale_note" not in stale.get_by_id("t1")


def test_a_task_missing_from_an_old_copy_is_an_error(stale):
    result = run(stale, ticktick_get_by_id("t9"))
    assert result["status"] == "error"
    assert "earlier copy" in result["error"]


class Flaky(FakeAccount):
    """Answers a sync, or not, as the test says."""

    down = False

    def sync(self):
        if self.down:
            raise RuntimeError("Could Not Complete Request (HTTP 429)")
        super().sync()


def _title(fake):
    return run(fake, ticktick_get_by_id("t1"))


def test_a_good_get_all_ends_the_staleness():
    fake = Flaky(task())
    fake.down = True
    assert "_stale_note" in _title(fake)
    fake.down = False
    run(fake, ticktick_get_all("projects"))
    assert "_stale_note" not in _title(fake)


def test_a_failed_get_all_starts_it():
    fake = Flaky(task())
    assert "_stale_note" not in _title(fake)
    fake.server["t1"]["title"] = "Edited in the app"
    fake.down = True
    assert "HTTP 429" in run(fake, ticktick_get_all("projects"))["error"]
    assert "_stale_note" in _title(fake)


def test_a_write_that_was_read_back_ends_the_staleness():
    fake = Flaky(task())
    fake.down = True
    assert "_stale_note" in _title(fake)
    fake.down = False
    run(fake, ticktick_create_task(title="New", project_id="p1"))
    assert "_stale_note" not in run(fake, ticktick_get_by_id("new1"))


def test_a_get_all_serves_the_read_after_it():
    fake = FakeAccount(task())
    run(fake, ticktick_get_all("tags"))
    run(fake, ticktick_get_by_id("t1"))
    assert fake.calls["sync"] == 1


def test_a_fresh_copy_answers_as_before():
    fake = FakeAccount(task())
    assert run(fake, ticktick_get_by_id("t1")) == task()
    assert run(fake, ticktick_get_by_id("t9")) == {}


def test_a_task_read_from_an_old_copy_can_be_sent_back(stale):
    read = run(stale, ticktick_get_by_id("t1"))
    fake = FakeAccount(task())
    result = run(fake, update_task({**read, "title": "New"}))
    assert result["title"] == "New"
    assert "_verification_warnings" not in result
