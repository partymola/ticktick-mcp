"""A read served from a copy that could not be refreshed says that it is one.

Without a word, an old answer and a current one look the same, and "not in the
list" is taken for "does not exist".
"""

import asyncio
import json
from unittest.mock import MagicMock, patch

import pytest

from ticktick_mcp.client import TickTickHTTPError
from ticktick_mcp.compact import DEFAULT_CHAR_BUDGET, render_task_list
from ticktick_mcp.freshness import reset_freshness_state
from ticktick_mcp.tools.completion_tools import ticktick_get_unprocessed_completions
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
        patch(
            "ticktick_mcp.tools.completion_tools.TickTickClientSingleton.get_client",
            return_value=fake,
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


READS = {
    "project": lambda: ticktick_get_tasks_from_project("p1"),
    "missing project": lambda: ticktick_get_tasks_from_project("p9"),
    "filter": lambda: ticktick_filter_tasks({"status": "uncompleted"}),
    "task": lambda: ticktick_get_by_id("t1"),
    "missing task": lambda: ticktick_get_by_id("t9"),
    "get_all": lambda: ticktick_get_all("projects"),
    "unknown project": lambda: ticktick_filter_tasks({"project_id": "Nope"}),
    "unknown tag": lambda: ticktick_filter_tasks({"tag_label": "Nope"}),
    "unknown project's queue": lambda: ticktick_get_unprocessed_completions("Nope"),
}


@pytest.mark.parametrize("name", sorted(READS))
def test_a_read_that_could_not_refresh_says_when_to_try_again(name):
    def said(status):
        reset_freshness_state()
        fake = FakeAccount(task())
        fake.sync = MagicMock(side_effect=TickTickHTTPError("Failed", status=status))
        return json.dumps(run(fake, READS[name]()))

    assert "wait a few minutes before trying again" in said(429)
    assert "Try again in a moment" in said(500)
    assert "wait a few minutes" not in said(500)


@pytest.mark.parametrize("status, wait", [(429, True), (500, False)])
def test_a_live_search_that_was_rate_limited_says_to_wait(status, wait):
    fake = FakeAccount()
    fake.http_get = MagicMock(side_effect=TickTickHTTPError("Failed", status=status))
    criteria = {"status": "completed", "completion_start_date": "2026-06-01"}
    error = run(fake, ticktick_filter_tasks(criteria))["error"]
    assert ("wait a few minutes before trying again" in error) is wait


def test_an_old_rate_limit_is_not_brought_up_after_a_good_sync():
    fake = Flaky(task())
    fake.sync = MagicMock(side_effect=TickTickHTTPError("Failed", status=429))
    run(fake, ticktick_get_by_id("t1"))
    fake.sync = MagicMock(side_effect=lambda: setattr(fake, "state", None))
    result = run(fake, ticktick_filter_tasks({"tag_label": "Nope"}))
    assert result["outcome"] == "tag_list_unverifiable"
    assert "Try again in a moment" in result["error"]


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
