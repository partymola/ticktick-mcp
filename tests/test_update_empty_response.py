"""Tests for the update_task empty-response ("didn't take") detector.

When the API echoes an empty response, update_task re-reads to determine
whether the change actually applied, and returns an actionable outcome
instead of a {"result": ""} that reads as success.
"""

import asyncio
import json
from unittest.mock import MagicMock, patch

import pytest

from ticktick_mcp.tools.task_tools import update_task


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def mock_client():
    client = MagicMock()
    client.state = {"projects": [{"id": "p1", "name": "One"}, {"id": "p2", "name": "Two"}]}
    return client


class TestUpdateEmptyResponse:
    def test_empty_response_and_change_did_not_apply_reports_no_op(self, mock_client):
        """Reopen (status:0) that the API silently ignores -> outcome no_op, actionable."""
        completed = {"id": "t1", "projectId": "p1", "status": 2, "title": "Task"}
        # pre-read returns the completed task; re-read after empty response
        # still shows status 2 -> the reopen did not take.
        mock_client.get_by_id = MagicMock(side_effect=[completed, completed])
        mock_client.task.update = MagicMock(return_value="")

        with patch(
            "ticktick_mcp.tools.task_tools.TickTickClientSingleton.get_client",
            return_value=mock_client,
        ):
            result = run(update_task(task_object={"id": "t1", "projectId": "p1", "status": 0}))

        parsed = json.loads(result)
        assert parsed["outcome"] == "no_op"
        assert "did not apply" in parsed["error"]
        assert "ticktick_get_by_id" in parsed["error"]

    def test_empty_response_but_change_applied_reports_updated(self, mock_client):
        """Empty echo but the re-read confirms the change took -> outcome updated."""
        completed = {"id": "t1", "projectId": "p1", "status": 2, "title": "Task"}
        reopened = {"id": "t1", "projectId": "p1", "status": 0, "title": "Task"}
        mock_client.get_by_id = MagicMock(side_effect=[completed, reopened])
        mock_client.task.update = MagicMock(return_value="")

        with patch(
            "ticktick_mcp.tools.task_tools.TickTickClientSingleton.get_client",
            return_value=mock_client,
        ):
            result = run(update_task(task_object={"id": "t1", "projectId": "p1", "status": 0}))

        parsed = json.loads(result)
        assert parsed["outcome"] == "updated"
        assert parsed["status"] == 0

    def test_normal_dict_response_unchanged(self, mock_client):
        """A normal (non-empty dict) update response returns the updated task."""
        existing = {"id": "t1", "projectId": "p1", "status": 0, "title": "Task", "priority": 0}
        mock_client.get_by_id = MagicMock(return_value=existing)
        mock_client.task.update = MagicMock(side_effect=lambda d: d)

        with patch(
            "ticktick_mcp.tools.task_tools.TickTickClientSingleton.get_client",
            return_value=mock_client,
        ):
            result = run(update_task(task_object={"id": "t1", "projectId": "p1", "priority": 5}))

        parsed = json.loads(result)
        # No no_op / didn't-apply path; returns the updated task.
        assert parsed.get("outcome") != "no_op"
        assert parsed["priority"] == 5


BEFORE = {
    "id": "t1",
    "projectId": "p1",
    "title": "Task",
    "content": "old",
    "desc": "old",
    "status": 0,
    "priority": 1,
    "timeZone": "Europe/London",
    "startDate": "2026-06-15T19:45:00.000+0000",
    "dueDate": "2026-06-15T19:45:00.000+0000",
    "isAllDay": False,
    "repeatFlag": "RRULE:FREQ=WEEKLY",
    "sortOrder": 1,
    "reminders": [{"id": "r1", "trigger": "TRIGGER:PT0S"}],
    "tags": ["home"],
    "items": [{"id": "i1", "title": "step", "status": 0, "sortOrder": 0}],
}
MONDAY = {"dueDate": "2026-06-22T20:45:00+01:00", "expectedDayOfWeek": "Monday"}


class TestWhatAnEmptyResponseMayClaim:
    """``updated`` needs the re-read to show every field asked for, whatever
    field it is. A re-read that shows no change is ``no_op``, and one that
    settles neither is ``unconfirmed`` and names what it could not see."""

    def _update(self, client, before, after, **fields):
        client.get_by_id = MagicMock(side_effect=[before, *[after] * 3])
        client.task.update = MagicMock(return_value="")
        with patch(
            "ticktick_mcp.tools.task_tools.TickTickClientSingleton.get_client",
            return_value=client,
        ):
            return json.loads(run(update_task({"id": "t1", **fields})))

    CHANGES = [
        ({"title": "New"}, {"title": "New"}),
        ({"content": "New"}, {"content": "New"}),
        ({"content": ""}, {"content": None}),
        ({"desc": "New"}, {"desc": "New"}),
        ({"priority": 5}, {"priority": 5}),
        ({"priority": 0}, {"priority": 0}),
        ({"projectId": "p2"}, {"projectId": "p2"}),
        ({"sortOrder": 9}, {"sortOrder": 9}),
        ({"timeZone": "Asia/Tokyo"}, {"timeZone": "Asia/Tokyo"}),
        (MONDAY, {"dueDate": "2026-06-22T19:45:00.000+0000"}),
        ({**MONDAY, "dueDate": "2026-06-22T20:45:00"}, {"dueDate": "2026-06-22T19:45:00.000+0000"}),
        ({"startDate": "2026-06-22T19:45:00Z"}, {"startDate": "2026-06-22T19:45:00.000+0000"}),
        ({"dueDate": None}, {"dueDate": None}),
        ({"isAllDay": True}, {"isAllDay": True}),
        ({"allDay": True}, {"isAllDay": True}),
        ({"repeatFlag": "RRULE:FREQ=DAILY"}, {"repeatFlag": "RRULE:FREQ=DAILY"}),
        ({"repeat": "RRULE:FREQ=DAILY"}, {"repeatFlag": "RRULE:FREQ=DAILY"}),
        (
            {"reminders": ["TRIGGER:-PT5M"]},
            {"reminders": [{"id": "r", "trigger": "TRIGGER:-PT5M"}]},
        ),
        ({"tags": ["Work", "home"]}, {"tags": ["home", "work"]}),
        (
            {"items": [{"title": "step", "status": 1}]},
            {"items": [{"id": "i1", "title": "step", "status": 1, "sortOrder": 0}]},
        ),
    ]

    @pytest.mark.parametrize("asked, landed", CHANGES)
    def test_a_change_the_re_read_shows_is_updated(self, mock_client, asked, landed):
        result = self._update(mock_client, BEFORE, {**BEFORE, **landed}, **asked)
        assert result["outcome"] == "updated"
        assert "_verification_warnings" not in result

    @pytest.mark.parametrize("asked, landed", CHANGES)
    def test_a_change_the_re_read_does_not_show_is_a_no_op(self, mock_client, asked, landed):
        result = self._update(mock_client, BEFORE, dict(BEFORE), **asked)
        assert result["outcome"] == "no_op"
        assert "did not apply" in result["error"]

    @pytest.mark.parametrize(
        "asked, landed",
        [
            ({"content": "New"}, {"content": "New, as the server rewrote it"}),
            (MONDAY, {"dueDate": "2026-06-22T00:00:00.000+0000"}),
            (MONDAY, {"dueDate": None}),
            ({"startDate": "whenever"}, {"startDate": "2026-06-22T00:00:00.000+0000"}),
            ({"startDate": "0001-01-01T00:00:00+14:00"}, {"startDate": "0001-01-01T00:00:00Z"}),
            ({"reminders": ["TRIGGER:-PT5M"]}, {"reminders": []}),
            ({"tags": ["work", "home"]}, {"tags": ["work"]}),
            ({"items": [{"title": "a"}, {"title": "b"}]}, {"items": [{"title": "a"}]}),
            (
                {"items": [{"title": "a"}, {"title": "b"}]},
                {"items": [{"title": "a"}, {"title": "c"}]},
            ),
            ({"startDate": "whenever"}, {"startDate": "some day"}),
        ],
    )
    def test_a_field_that_changed_to_something_else_is_named(self, mock_client, asked, landed):
        """The server rewrites some values, so this is no failure either."""
        (field,) = landed
        result = self._update(mock_client, BEFORE, {**BEFORE, **landed}, **asked)
        assert result["outcome"] == "unconfirmed"
        assert [w.split(":")[0] for w in result["_verification_warnings"]] == [field]
        assert "error" not in result

    def test_a_half_landed_update_names_only_the_half_that_did_not(self, mock_client):
        after = {**BEFORE, "title": "New"}
        result = self._update(mock_client, BEFORE, after, title="New", **MONDAY)
        assert result["outcome"] == "unconfirmed"
        assert [w.split(":")[0] for w in result["_verification_warnings"]] == ["dueDate"]

    def test_a_task_that_left_the_list_is_not_said_to_be_unchanged(self, mock_client):
        """Completing a task takes it out of the list that is read back."""
        result = self._update(mock_client, BEFORE, {}, status=2, reminders=[])
        assert result["outcome"] == "unconfirmed"
        named = {w.split(":")[0] for w in result["_verification_warnings"]}
        assert named == {"status", "reminders"}
        assert "reminders" not in result

    @pytest.mark.parametrize("unread", [{}, None])
    def test_a_task_nobody_can_read_is_not_said_to_be_unchanged(self, mock_client, unread):
        """A completed task is never in the list, whether or not this landed."""
        result = self._update(mock_client, {}, unread, projectId="p1", title="New")
        assert result["outcome"] == "unconfirmed"
        assert "error" not in result
        named = {w.split(":")[0] for w in result["_verification_warnings"]}
        assert named == {"projectId", "title"}

    def test_a_completion_that_left_the_list_is_not_said_to_have_failed(self, mock_client):
        """A stored task need not carry a status, so before and after look alike."""
        before = {k: v for k, v in BEFORE.items() if k != "status"}
        assert self._update(mock_client, before, {}, status=2)["outcome"] == "unconfirmed"

    def test_an_update_naming_nothing_claims_nothing_of_an_unread_task(self, mock_client):
        assert self._update(mock_client, BEFORE, {})["outcome"] == "unconfirmed"

    @pytest.mark.parametrize(
        "local, stored",
        [
            ("2026-10-25T01:30:00", "2026-10-25T00:30:00.000+0000"),
            ("2026-03-29T01:30:00", "2026-03-29T01:30:00.000+0000"),
        ],
    )
    def test_a_time_the_clocks_change_over_is_the_moment_it_stands_for(
        self, mock_client, local, stored
    ):
        after = {**BEFORE, "startDate": stored}
        assert self._update(mock_client, BEFORE, after, startDate=local)["outcome"] == "updated"

    @pytest.mark.parametrize("zone", [None, "Not/AZone"])
    def test_a_local_time_with_no_zone_to_read_it_in_is_unconfirmed(self, mock_client, zone):
        after = {**BEFORE, "timeZone": zone, "startDate": "2026-06-22T19:45:00.000+0000"}
        result = self._update(mock_client, BEFORE, after, startDate="2026-06-22T19:45:00")
        assert result["outcome"] == "unconfirmed"

    def test_a_null_for_reminders_asks_for_nothing(self, mock_client):
        after = {**BEFORE, "title": "New"}
        result = self._update(mock_client, BEFORE, after, title="New", reminders=None)
        assert result["outcome"] == "updated"

    def test_a_reminder_clear_still_runs_beside_an_unconfirmed_field(self, mock_client):
        after = {**BEFORE, "startDate": "2026-07-01T00:00:00.000+0000"}
        result = self._update(
            mock_client, BEFORE, after, startDate="2026-06-30T20:00:00Z", reminders=[]
        )
        mock_client.http_post.assert_called_once()
        assert result["outcome"] == "unconfirmed"
        named = {w.split(":")[0] for w in result["_verification_warnings"]}
        assert named == {"startDate", "reminders"}


class TestEmptyPreReadNeedsProjectId:
    """An id not in local sync state (get_by_id -> {}) with no projectId is a
    dead end: the projectId-less POST always no-ops. Catch it before POSTing
    and name the action that works (supply projectId) instead of retry advice.
    """

    def test_empty_preread_no_projectid_returns_needs_project_id(self, mock_client):
        """Completed-history / unknown id, no projectId -> needs_project_id, no POST."""
        mock_client.get_by_id = MagicMock(return_value={})
        mock_client.task.update = MagicMock(return_value="")

        with patch(
            "ticktick_mcp.tools.task_tools.TickTickClientSingleton.get_client",
            return_value=mock_client,
        ):
            result = run(update_task(task_object={"id": "hist1", "status": 0}))

        parsed = json.loads(result)
        assert parsed["outcome"] == "needs_project_id"
        assert "projectId" in parsed["error"]
        # The futile POST is skipped entirely.
        mock_client.task.update.assert_not_called()

    def test_empty_preread_with_projectid_falls_through_and_reopens(self, mock_client):
        """Same empty pre-read but projectId supplied -> routable reopen succeeds."""
        reopened = {"id": "hist1", "projectId": "p1", "status": 0, "title": "Task"}
        mock_client.get_by_id = MagicMock(return_value={})
        mock_client.task.update = MagicMock(return_value=reopened)

        with patch(
            "ticktick_mcp.tools.task_tools.TickTickClientSingleton.get_client",
            return_value=mock_client,
        ):
            result = run(update_task(task_object={"id": "hist1", "projectId": "p1", "status": 0}))

        parsed = json.loads(result)
        assert parsed.get("outcome") not in ("needs_project_id", "no_op")
        assert parsed["status"] == 0
        # The routable body was actually POSTed.
        mock_client.task.update.assert_called_once()


class TestNoOpMessageHasNoDeadEndAdvice:
    def test_generic_no_op_message_drops_recurring_retry_parenthetical(self, mock_client):
        """The generic no_op error must not carry the un-retryable
        'common when reopening a completed recurring occurrence' advice."""
        completed = {"id": "t1", "projectId": "p1", "status": 2, "title": "Task"}
        mock_client.get_by_id = MagicMock(side_effect=[completed, completed])
        mock_client.task.update = MagicMock(return_value="")

        with patch(
            "ticktick_mcp.tools.task_tools.TickTickClientSingleton.get_client",
            return_value=mock_client,
        ):
            result = run(update_task(task_object={"id": "t1", "projectId": "p1", "status": 0}))

        parsed = json.loads(result)
        assert parsed["outcome"] == "no_op"
        assert "did not apply" in parsed["error"]
        assert "ticktick_get_by_id" in parsed["error"]
        assert "common when reopening" not in parsed["error"]


class TestRecurringReopenNoEffect:
    """Reopening a rolled-forward recurring task by its series id via a bare
    status:0 is a silent false-success: it changes nothing and does not undo
    the completion. Refuse with an explanation, but never block a real edit.
    """

    def _recurring_open(self):
        return {
            "id": "series1",
            "projectId": "p1",
            "title": "Daily standup",
            "status": 0,
            "repeatFlag": "RRULE:FREQ=DAILY;INTERVAL=1",
            "repeatFrom": "2",
            "dueDate": "2026-06-01T11:00:00.000+0000",
        }

    def test_bare_status0_on_recurring_series_id_is_refused(self, mock_client):
        mock_client.get_by_id = MagicMock(return_value=self._recurring_open())

        with patch(
            "ticktick_mcp.tools.task_tools.TickTickClientSingleton.get_client",
            return_value=mock_client,
        ):
            result = run(update_task(task_object={"id": "series1", "status": 0}))

        parsed = json.loads(result)
        assert parsed["outcome"] == "reopen_no_effect"
        assert parsed["status"] == "error"
        assert "does NOT undo" in parsed["error"]
        # No futile / misleading POST is issued.
        mock_client.task.update.assert_not_called()

    def test_status0_with_another_field_change_proceeds(self, mock_client):
        """A real edit that happens to carry status:0 must NOT be refused."""
        mock_client.get_by_id = MagicMock(return_value=self._recurring_open())
        mock_client.task.update = MagicMock(side_effect=lambda d: d)

        with patch(
            "ticktick_mcp.tools.task_tools.TickTickClientSingleton.get_client",
            return_value=mock_client,
        ):
            result = run(update_task(task_object={"id": "series1", "status": 0, "priority": 5}))

        parsed = json.loads(result)
        assert parsed.get("outcome") != "reopen_no_effect"
        assert parsed["priority"] == 5
        mock_client.task.update.assert_called_once()

    def test_bare_status0_on_nonrecurring_open_task_proceeds(self, mock_client):
        """The guard is recurring-only; non-recurring tasks are unaffected."""
        existing = {"id": "t9", "projectId": "p1", "title": "One-off", "status": 0}
        mock_client.get_by_id = MagicMock(return_value=existing)
        mock_client.task.update = MagicMock(side_effect=lambda d: d)

        with patch(
            "ticktick_mcp.tools.task_tools.TickTickClientSingleton.get_client",
            return_value=mock_client,
        ):
            result = run(update_task(task_object={"id": "t9", "status": 0}))

        parsed = json.loads(result)
        assert parsed.get("outcome") != "reopen_no_effect"
        mock_client.task.update.assert_called_once()
