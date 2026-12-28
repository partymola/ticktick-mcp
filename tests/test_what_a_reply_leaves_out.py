"""A reply leaves out what the caller knows, and nothing that would tell it more.

Every reply stays in a model's context for the rest of the conversation, so
fields that say nothing are left out. Each test here holds one thing that
must survive that: a change that did not take, a note, a date.
"""

import asyncio
import datetime
import json
import re
from unittest.mock import patch

import pytest

from ticktick_mcp.compact import COMPACT_FIELDS, SYNC_FIELDS, compact_task
from ticktick_mcp.tools import task_tools
from ticktick_mcp.tools.completion_tools import ticktick_get_unprocessed_completions
from ticktick_mcp.tools.filter_tools import ticktick_filter_tasks
from ticktick_mcp.tools.task_tools import (
    ticktick_create_task,
    ticktick_get_tasks_from_project,
    update_task,
)

from .fake_account import FakeAccount, task

SYNC = {
    "etag": "e1",
    "etimestamp": 1,
    "creator": 1,
    "createdTime": "2026-06-01T09:00:00.000+0000",
    "modifiedTime": "2026-06-02T09:00:00.000+0000",
}
DUE = "2026-06-15T19:45:00.000+0000"
PLAIN = task(
    content="",
    startDate=DUE,
    dueDate=DUE,
    timeZone="Europe/London",
    isAllDay=False,
    priority=0,
    tags=[],
    items=[],
    **SYNC,
)


def run(fake, call):
    get_client = "TickTickClientSingleton.get_client"
    with (
        patch(f"ticktick_mcp.tools.task_tools.{get_client}", return_value=fake),
        patch(f"ticktick_mcp.tools.filter_tools.{get_client}", return_value=fake),
        patch(f"ticktick_mcp.tools.completion_tools.{get_client}", return_value=fake),
        patch(f"ticktick_mcp.helpers.{get_client}", return_value=fake),
    ):
        return json.loads(asyncio.run(call))


class TestARowOfAList:
    def test_a_plain_task_is_its_title_and_date(self):
        assert compact_task(PLAIN, "p1") == {
            "id": "t1",
            "title": "Task t1",
            "dueDate": DUE,
            "timeZone": "Europe/London",
        }

    def test_every_field_that_says_something_stays(self):
        said = {
            "id": "t1",
            "projectId": "p1",
            "title": "T",
            "dueDate": DUE,
            "startDate": "2026-06-14T19:45:00.000+0000",
            "completedTime": DUE,
            "priority": 5,
            "status": 2,
            "isAllDay": True,
            "timeZone": "Europe/London",
            "tags": ["home"],
        }
        assert set(said) == set(COMPACT_FIELDS)
        assert compact_task({**said, "content": "Note"}) == {**said, "contentPreview": "Note"}

    @pytest.mark.parametrize("due", [{}, {"dueDate": None}, {"dueDate": DUE}])
    @pytest.mark.parametrize("start", ["2026-06-14T19:45:00.000+0000", DUE.replace("19:", "09:")])
    def test_a_start_that_is_not_the_due_date_stays(self, due, start):
        """Without it a task over several days or hours looks like one moment,
        and a task with only a start looks undated."""
        assert compact_task(task(startDate=start, **due))["startDate"] == start

    def test_a_row_from_another_project_says_so(self):
        assert compact_task(task(projectId="p2"), "p1")["projectId"] == "p2"

    @pytest.mark.parametrize("status", [2, -1])
    def test_a_task_that_is_not_open_says_so(self, status):
        row = compact_task(task(completedTime=DUE) | {"status": status})
        assert (row["status"], row["completedTime"]) == (status, DUE)

    def test_a_reopened_task_does_not_look_completed(self):
        assert "completedTime" not in compact_task(task(completedTime=DUE))

    def test_an_empty_title_stays(self):
        assert compact_task(task(title=""))["title"] == ""


LISTS = {
    "project": lambda **k: ticktick_get_tasks_from_project("One", **k),
    "filter": lambda **k: ticktick_filter_tasks({"project_id": "One"}, **k),
}


class TestTheLists:
    @pytest.mark.parametrize("name", sorted(LISTS))
    def test_titles_are_the_compact_rows_without_the_preview(self, name):
        fake = FakeAccount(task(content="Note", priority=3), task("t2", dueDate=DUE))
        compact = run(fake, LISTS[name]())
        assert [t.pop("contentPreview", None) for t in compact] == ["Note", None]
        assert run(fake, LISTS[name](detail=" Titles ")) == compact

    @pytest.mark.parametrize("name", sorted(LISTS))
    def test_the_project_asked_for_is_not_repeated(self, name):
        (row,) = run(FakeAccount(task()), LISTS[name]())
        assert "projectId" not in row

    @pytest.mark.parametrize("name", sorted(LISTS))
    def test_titles_from_an_earlier_copy_say_so(self, name):
        fake = FakeAccount(task())
        fake.lost_after_write = True
        fake.sent.append("a write, so every sync now fails")
        assert list(run(fake, LISTS[name](detail="titles"))[-1]) == ["_stale_note"]

    def test_a_list_over_every_project_says_which(self):
        rows = run(FakeAccount(task(), task("t2", projectId="p2")), ticktick_filter_tasks({}))
        assert [t["projectId"] for t in rows] == ["p1", "p2"]

    @pytest.mark.parametrize("detail, offered", [("compact", True), ("titles", False)])
    def test_a_list_cut_short_names_a_shorter_view(self, detail, offered):
        tasks = [task(f"t{n}", content="x" * 200, title="T" * 150) for n in range(400)]
        *_, note = run(FakeAccount(*tasks), ticktick_get_tasks_from_project("p1", detail))
        assert ('detail="titles"' in note["_truncation_note"]) is offered
        assert 'detail="full"' not in note["_truncation_note"]


@pytest.mark.parametrize("tool", [ticktick_get_tasks_from_project, ticktick_filter_tasks])
def test_the_description_names_every_field_a_row_can_hold(tool):
    """Any other is hidden even when set. Taken for "the task has none", a
    missing checklist is overwritten."""
    doc = " ".join(tool.__doc__.split())
    named = doc.split("A task holds only ")[1].split(" One of these")[0]
    assert re.findall(r"``(\w+)``", named) == [*COMPACT_FIELDS, "compact", "contentPreview"]
    hidden = {"desc": "x", "items": [{"title": "x"}], "reminders": ["x"], "repeatFlag": "x"}
    hidden |= {"parentId": "x", "attachments": [{"id": "x"}]}
    assert compact_task(task(**hidden)) == {"id": "t1", "projectId": "p1", "title": "Task t1"}
    assert "Nothing else shows even when set, such as ``desc``, checklist ``items``" in doc


class TestAWrite:
    """``content`` is compared with what was sent, so it goes when they agree.
    Most other fields are not, so the reply is the only sign one was ignored."""

    WRITES = {
        "create": lambda **k: ticktick_create_task(title="T", project_id="p1", **k),
        "update": lambda **k: update_task({"id": "t1", **k}),
    }

    @pytest.mark.parametrize("name", sorted(WRITES))
    @pytest.mark.parametrize("synced", [True, False])
    def test_a_note_stored_as_sent_is_not_sent_back(self, name, synced):
        fake = FakeAccount(task(**SYNC))
        fake.lost_after_write = not synced
        result = run(fake, self.WRITES[name](content="A note"))
        assert result["title"]
        assert "content" not in result
        assert not SYNC_FIELDS & result.keys()

    @pytest.mark.parametrize("synced", [True, False])
    def test_a_note_the_caller_did_not_name_is_shown(self, synced):
        """It may have been changed in the app since the caller read it, and
        adding to the old copy would undo that."""
        fake = FakeAccount(task(content="Changed in the app"))
        fake.lost_after_write = not synced
        result = run(fake, update_task({"id": "t1", "priority": 5}))
        assert result["content"] == "Changed in the app"

    @pytest.mark.parametrize("name", sorted(WRITES))
    @pytest.mark.parametrize("synced", [True, False])
    @pytest.mark.parametrize("held", ["", "Another note", None])
    def test_a_note_that_differs_is_shown_with_a_warning(self, name, synced, held):
        fake = FakeAccount(task(content="Old"))
        fake.lost_after_write = not synced
        store = fake._store
        fake._store = lambda kept, sent: store(kept, {**sent, "content": held})
        result = run(fake, self.WRITES[name](content="New"))
        assert result["content"] == held
        assert any(w.startswith("content:") for w in result["_verification_warnings"])

    def test_a_note_that_a_null_did_not_remove_is_shown(self):
        fake = FakeAccount(task(content="Old"))
        fake.echo = {"content": "Old"}
        assert run(fake, update_task({"id": "t1", "content": None}))["content"] == "Old"

    @pytest.mark.parametrize(
        "asked, held",
        [
            ({"tags": ["new"]}, {"tags": []}),
            ({"desc": "New"}, {"desc": ""}),
            ({"items": [{"title": "a"}]}, {"items": []}),
            ({"isAllDay": True}, {"isAllDay": False}),
            ({"sortOrder": 5}, {"sortOrder": 0}),
            ({"status": 2}, {"status": 0}),
        ],
    )
    @pytest.mark.parametrize("synced", [True, False])
    def test_a_change_that_was_ignored_still_shows(self, asked, held, synced):
        fake = FakeAccount(task(**held))
        fake.lost_after_write = not synced
        fake.echo = held
        ((field, value),) = held.items()
        assert run(fake, update_task({"id": "t1", **asked}))[field] == value

    def test_a_new_task_shows_the_checklist_and_subtitle_it_was_not_given(self):
        fake = FakeAccount()
        store = fake._store
        fake._store = lambda kept, sent: store(kept, {**sent, "items": [], "desc": ""})
        result = run(fake, ticktick_create_task(title="T", desc="D", items=[{"title": "a"}]))
        assert (result["items"], result["desc"]) == ([], "")

    def test_an_update_that_did_not_apply_shows_the_whole_task(self):
        fake = FakeAccount(task(content="Old", **SYNC))
        fake.empty_reply = True
        fake._store = lambda kept, sent: None
        result = run(fake, update_task({"id": "t1", "content": "New"}))
        assert result.pop("outcome") == "no_op"
        assert result.items() >= task(content="Old", **SYNC).items()

    def test_an_answer_read_back_shows_an_untouched_note_that_went(self):
        """TickTick answered with nothing, and only the caller's own fields are
        compared then, so the task as read back is the only sign."""
        fake = FakeAccount(task(content="Old"))
        fake.empty_reply = True
        store = fake._store
        fake._store = lambda held, sent: store(held, {**sent, "content": ""})
        result = run(fake, update_task({"id": "t1", "priority": 5}))
        assert result["outcome"] == "updated"
        assert result["content"] == ""


class TestATrimmedReplySentBack:
    @pytest.mark.parametrize(
        "read",
        [
            lambda: ticktick_get_tasks_from_project("p1"),
            lambda: ticktick_get_tasks_from_project("p1", "titles"),
            lambda: update_task({"id": "t1", "priority": 3}),
        ],
    )
    def test_it_loses_nothing_the_task_holds(self, read):
        fake = FakeAccount({**PLAIN, "content": "Note", "tags": ["home"], "priority": 3})
        reply = run(fake, read())
        row = reply[0] if isinstance(reply, list) else reply
        before = dict(fake.server["t1"])
        result = run(fake, update_task({**row, "title": "New"}))
        assert "error" not in result
        assert fake.server["t1"] == {**before, "title": "New"}

    def test_what_a_reply_adds_is_not_refused(self):
        assert {"contentPreview"} <= task_tools._BOOKKEEPING_FIELDS
        assert {"completedTime"} <= task_tools._READ_ONLY_FIELDS


class TestTheCompletionQueue:
    NOW = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000+0000")

    def _queue(self, *completed):
        fake = FakeAccount()
        fake.http_get = lambda url, **kwargs: list(completed)
        return run(fake, ticktick_get_unprocessed_completions("p1", days=1))

    def test_a_task_with_no_note_is_what_was_done_and_when(self):
        done = {**PLAIN, "status": 2, "completedTime": self.NOW}
        (row,) = self._queue(done)
        assert row == {
            "id": "t1",
            "projectId": "p1",
            "title": "Task t1",
            "status": 2,
            "startDate": DUE,
            "dueDate": DUE,
            "timeZone": "Europe/London",
            "completedTime": self.NOW,
        }

    def test_a_note_and_every_field_that_is_set_are_kept(self):
        note = {
            "content": "Feedback: " + "x" * 400,
            "desc": "Feedback in the subtitle",
            "items": [{"title": "step", "status": 0}],
            "repeatTaskId": "series1",
            "attachments": [{"id": "a1"}],
            "commentCount": 1,
            "parentId": "t9",
            "isAllDay": True,
            "priority": 5,
            "tags": ["home"],
        }
        (row,) = self._queue(task(status=2, completedTime=self.NOW, **note))
        assert {k: row[k] for k in note} == note
