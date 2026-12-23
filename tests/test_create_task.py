"""create_task sends every field it was given, whatever the builder made of it."""

import asyncio
import json
from unittest.mock import MagicMock, patch

import pytest

from ticktick_mcp.tools.task_tools import ticktick_create_task

from .fake_account import FakeAccount


def run(coro):
    """Helper to run an async function synchronously."""
    return asyncio.run(coro)


# --- Fixtures ---


@pytest.fixture
def mock_client():
    """Create a mock TickTick client with task.builder and task.create methods."""
    client = MagicMock()

    def fake_create(task_dict):
        result = dict(task_dict)
        result["id"] = "new_task_id_123"
        return result

    client.task.create = MagicMock(side_effect=fake_create)
    return client


# --- Tests: Fields missing from builder output ---


class TestCreateTaskBuilderMissingFields:
    def test_dates_included_when_builder_omits_them(self, mock_client):
        """If builder output lacks startDate/dueDate, create_task adds them."""
        mock_client.task.builder = MagicMock(
            return_value={
                "title": "Test task",
                "projectId": "proj123",
            }
        )

        with (
            patch(
                "ticktick_mcp.tools.task_tools.TickTickClientSingleton.get_client",
                return_value=mock_client,
            ),
            patch(
                "ticktick_mcp.tools.task_tools.convert_date_to_tick_tick_format",
                side_effect=lambda dt, tz: dt.isoformat(),
            ),
        ):
            run(
                ticktick_create_task(
                    title="Test task",
                    project_id="proj123",
                    start_date="2024-08-01T09:00:00+00:00",
                    due_date="2024-08-01T17:00:00+00:00",
                    expected_day_of_week="Thursday",
                    time_zone="Europe/London",
                )
            )

        created_dict = mock_client.task.create.call_args[0][0]
        assert "startDate" in created_dict
        assert "dueDate" in created_dict
        assert created_dict["startDate"] is not None
        assert created_dict["dueDate"] is not None

    def test_reminders_included_when_builder_omits_them(self, mock_client):
        """If builder output lacks reminders, create_task adds them."""
        mock_client.task.builder = MagicMock(
            return_value={
                "title": "Test task",
            }
        )

        with patch(
            "ticktick_mcp.tools.task_tools.TickTickClientSingleton.get_client",
            return_value=mock_client,
        ):
            run(
                ticktick_create_task(
                    title="Test task",
                    reminders=["TRIGGER:-PT30M", "TRIGGER:PT0S"],
                )
            )

        created_dict = mock_client.task.create.call_args[0][0]
        assert created_dict["reminders"] == ["TRIGGER:-PT30M", "TRIGGER:PT0S"]

    def test_priority_included_when_builder_omits_it(self, mock_client):
        """If builder output lacks priority, create_task adds it."""
        mock_client.task.builder = MagicMock(
            return_value={
                "title": "Test task",
            }
        )

        with patch(
            "ticktick_mcp.tools.task_tools.TickTickClientSingleton.get_client",
            return_value=mock_client,
        ):
            run(
                ticktick_create_task(
                    title="Test task",
                    priority=5,
                )
            )

        created_dict = mock_client.task.create.call_args[0][0]
        assert created_dict["priority"] == 5

    def test_timezone_included_when_builder_omits_it(self, mock_client):
        """If builder output lacks timeZone, create_task adds it."""
        mock_client.task.builder = MagicMock(
            return_value={
                "title": "Test task",
            }
        )

        with patch(
            "ticktick_mcp.tools.task_tools.TickTickClientSingleton.get_client",
            return_value=mock_client,
        ):
            run(
                ticktick_create_task(
                    title="Test task",
                    time_zone="Asia/Seoul",
                )
            )

        created_dict = mock_client.task.create.call_args[0][0]
        assert created_dict["timeZone"] == "Asia/Seoul"

    def test_priority_zero_included_when_builder_omits_it(self, mock_client):
        """priority=0 (None priority) should still be added if builder omits it,
        since the caller explicitly provided it."""
        mock_client.task.builder = MagicMock(
            return_value={
                "title": "Test task",
            }
        )

        with patch(
            "ticktick_mcp.tools.task_tools.TickTickClientSingleton.get_client",
            return_value=mock_client,
        ):
            run(
                ticktick_create_task(
                    title="Test task",
                    priority=0,
                )
            )

        created_dict = mock_client.task.create.call_args[0][0]
        assert "priority" in created_dict
        assert created_dict["priority"] == 0


# --- Tests: Fields already in builder output ---


class TestCreateTaskBuilderFieldsPreserved:
    def test_the_dates_asked_for_win_over_the_builders(self, mock_client):
        """The builder moves a due date by a day in a case this tool must not."""
        mock_client.task.builder = MagicMock(
            return_value={
                "title": "Test task",
                "startDate": "2024-08-02T09:00:00+0000",
                "dueDate": "2024-08-02T17:00:00+0000",
            }
        )

        with patch(
            "ticktick_mcp.tools.task_tools.TickTickClientSingleton.get_client",
            return_value=mock_client,
        ):
            run(
                ticktick_create_task(
                    title="Test task",
                    start_date="2024-08-01T09:00:00+00:00",
                    due_date="2024-08-01T17:00:00+00:00",
                    expected_day_of_week="Thursday",
                )
            )

        created_dict = mock_client.task.create.call_args[0][0]
        assert created_dict["startDate"] == "2024-08-01T09:00:00+0000"
        assert created_dict["dueDate"] == "2024-08-01T17:00:00+0000"

    def test_builder_reminders_not_overwritten(self, mock_client):
        """If builder already includes reminders, create_task does not overwrite them."""
        builder_reminders = ["TRIGGER:-PT15M"]
        mock_client.task.builder = MagicMock(
            return_value={
                "title": "Test task",
                "reminders": builder_reminders,
            }
        )

        with patch(
            "ticktick_mcp.tools.task_tools.TickTickClientSingleton.get_client",
            return_value=mock_client,
        ):
            run(
                ticktick_create_task(
                    title="Test task",
                    reminders=["TRIGGER:-PT30M"],
                )
            )

        created_dict = mock_client.task.create.call_args[0][0]
        assert created_dict["reminders"] == builder_reminders

    def test_builder_priority_not_overwritten(self, mock_client):
        """If builder already includes priority, create_task does not overwrite it."""
        mock_client.task.builder = MagicMock(
            return_value={
                "title": "Test task",
                "priority": 3,
            }
        )

        with patch(
            "ticktick_mcp.tools.task_tools.TickTickClientSingleton.get_client",
            return_value=mock_client,
        ):
            run(
                ticktick_create_task(
                    title="Test task",
                    priority=5,
                )
            )

        created_dict = mock_client.task.create.call_args[0][0]
        assert created_dict["priority"] == 3

    def test_builder_timezone_not_overwritten(self, mock_client):
        """If builder already includes timeZone, create_task does not overwrite it."""
        mock_client.task.builder = MagicMock(
            return_value={
                "title": "Test task",
                "timeZone": "Asia/Tokyo",
            }
        )

        with patch(
            "ticktick_mcp.tools.task_tools.TickTickClientSingleton.get_client",
            return_value=mock_client,
        ):
            run(
                ticktick_create_task(
                    title="Test task",
                    time_zone="Europe/London",
                )
            )

        created_dict = mock_client.task.create.call_args[0][0]
        assert created_dict["timeZone"] == "Asia/Tokyo"


# --- Tests: No fields to add ---


class TestCreateTaskNoExtraFields:
    def test_no_dates_no_extras_added(self, mock_client):
        """If no dates/reminders/priority were requested, nothing extra should be added."""
        mock_client.task.builder = MagicMock(
            return_value={
                "title": "Simple task",
            }
        )

        with patch(
            "ticktick_mcp.tools.task_tools.TickTickClientSingleton.get_client",
            return_value=mock_client,
        ):
            run(ticktick_create_task(title="Simple task"))

        created_dict = mock_client.task.create.call_args[0][0]
        # Should only have what builder returned (create adds id, but we check the input)
        assert "startDate" not in created_dict
        assert "dueDate" not in created_dict
        assert "reminders" not in created_dict
        assert "priority" not in created_dict
        assert "timeZone" not in created_dict

    def test_none_priority_not_added(self, mock_client):
        """priority=None (default) should NOT trigger the fallback."""
        mock_client.task.builder = MagicMock(
            return_value={
                "title": "Task",
            }
        )

        with patch(
            "ticktick_mcp.tools.task_tools.TickTickClientSingleton.get_client",
            return_value=mock_client,
        ):
            run(ticktick_create_task(title="Task"))

        created_dict = mock_client.task.create.call_args[0][0]
        assert "priority" not in created_dict


# --- Tests: What reaches TickTick, through the real builder ---


def _sent(**fields):
    account = FakeAccount()
    with patch(
        "ticktick_mcp.tools.task_tools.TickTickClientSingleton.get_client", return_value=account
    ):
        reply = json.loads(run(ticktick_create_task(title="Task", **fields)))
    ((path, body),) = account.sent
    assert path == "/open/v1/task"
    assert not {"repeat", "allDay"} & body.keys()
    return body, " ".join(reply.get("_verification_warnings", []))


MONDAY = {"due_date": "2026-06-15T09:00:00Z", "expected_day_of_week": "Monday"}
MIDNIGHT = {"due_date": "2026-06-15T00:00:00", "expected_day_of_week": "Monday"}


class TestTheBodySent:
    """The builder's own names, ``repeat`` and ``allDay``, are not the ones a
    task holds, and an update has to translate them too."""

    def test_a_repeat_rule_is_sent_as_repeat_flag(self):
        body, warnings = _sent(repeat="RRULE:FREQ=DAILY", **MONDAY)
        assert body["repeatFlag"] == "RRULE:FREQ=DAILY"
        assert "repeat" not in warnings

    @pytest.mark.parametrize("all_day", [True, False])
    def test_all_day_is_sent_as_is_all_day(self, all_day):
        body, warnings = _sent(all_day=all_day, **MONDAY)
        assert body["isAllDay"] is all_day
        assert ("Task is all-day" in warnings) is all_day

    @pytest.mark.parametrize(
        "start, due, all_day",
        [("2026-06-15T00:00:00", MIDNIGHT, True), ("2026-06-15T08:00:00", MONDAY, False)],
    )
    def test_what_the_builder_works_out_is_sent_as_is_all_day(self, start, due, all_day):
        body, warnings = _sent(start_date=start, **due)
        assert body["isAllDay"] is all_day
        assert ("Task is all-day" in warnings) is all_day

    @pytest.mark.parametrize("all_day", [True, False, None])
    @pytest.mark.parametrize("written", ["2026-06-15", "2026-06-15T00:00:00"])
    def test_a_single_day_is_due_on_that_day(self, all_day, written):
        """The builder would send the 16th."""
        body, _ = _sent(
            start_date=written, due_date=written, expected_day_of_week="Monday", all_day=all_day
        )
        assert body["startDate"] == body["dueDate"] == "2026-06-14T23:00:00+0000"
        assert body["isAllDay"] is (all_day is not False)

    @pytest.mark.parametrize("all_day", [True, False, None])
    @pytest.mark.parametrize("due", ["2026-06-15T00:00:00Z", "2026-06-15T09:00:00Z"])
    @pytest.mark.parametrize("start", ["2026-06-10T00:00:00Z", "2026-06-10T09:00:00Z"])
    def test_two_dates_are_sent_as_written(self, start, due, all_day):
        body, _ = _sent(
            start_date=start, due_date=due, expected_day_of_week="Monday", all_day=all_day
        )
        assert body["startDate"] == start.replace("Z", "+0000")
        assert body["dueDate"] == due.replace("Z", "+0000")

    def test_a_blank_time_zone_is_read_as_none_given(self):
        body, _ = _sent(start_date="2026-06-15", time_zone="", **MONDAY)
        assert body["startDate"] == "2026-06-14T23:00:00+0000"
        assert "timeZone" not in body

    def test_neither_is_sent_unasked(self):
        body, _ = _sent()
        assert not {"repeatFlag", "isAllDay"} & body.keys()


# --- Tests: Default timezone fallback ---


class TestCreateTaskTimezoneDefault:
    @pytest.mark.parametrize(
        "account, given, sent",
        [
            ("Pacific/Kiritimati", None, "2026-06-15T06:00:00+0000"),
            ("Pacific/Pago_Pago", None, "2026-06-16T07:00:00+0000"),
            ("Pacific/Kiritimati", "Pacific/Pago_Pago", "2026-06-16T07:00:00+0000"),
        ],
    )
    def test_a_local_due_date_is_read_in_the_accounts_zone(self, mock_client, account, given, sent):
        """No host zone gives the answer for both accounts."""
        mock_client.time_zone = account
        mock_client.task.builder = MagicMock(return_value={"title": "Task"})
        with patch(
            "ticktick_mcp.tools.task_tools.TickTickClientSingleton.get_client",
            return_value=mock_client,
        ):
            run(
                ticktick_create_task(
                    title="Task",
                    due_date="2026-06-15T20:00:00",
                    expected_day_of_week="Monday",
                    time_zone=given,
                )
            )
        assert mock_client.task.create.call_args[0][0]["dueDate"] == sent

    @pytest.mark.parametrize("unread", [None, ""])
    def test_the_hosts_zone_is_used_when_the_accounts_cannot_be_read(self, mock_client, unread):
        mock_client.time_zone = unread
        mock_client.task.builder = MagicMock(
            return_value={
                "title": "Task",
            }
        )

        with (
            patch(
                "ticktick_mcp.tools.task_tools.TickTickClientSingleton.get_client",
                return_value=mock_client,
            ),
            patch(
                "ticktick_mcp.tools.task_tools.get_localzone",
            ) as mock_localzone,
            patch(
                "ticktick_mcp.tools.task_tools.convert_date_to_tick_tick_format",
                return_value="2024-08-01T17:00:00+0100",
            ) as mock_convert,
        ):
            mock_localzone.return_value.key = "Europe/London"

            run(
                ticktick_create_task(
                    title="Task",
                    due_date="2024-08-01T17:00:00+01:00",
                    expected_day_of_week="Thursday",
                )
            )

        mock_convert.assert_called_once()
        args = mock_convert.call_args[0]
        assert args[1] == "Europe/London"


# --- Tests: Error handling ---


class TestCreateTaskErrorHandling:
    def test_invalid_date_format_returns_error(self, mock_client):
        """Invalid ISO date format should return an error, not crash."""
        with patch(
            "ticktick_mcp.tools.task_tools.TickTickClientSingleton.get_client",
            return_value=mock_client,
        ):
            result = run(
                ticktick_create_task(
                    title="Test",
                    due_date="not-a-date",
                )
            )

        parsed = json.loads(result)
        assert "error" in parsed
        assert "Invalid date format" in parsed["error"]

    def test_client_exception_returns_error(self, mock_client):
        """Exceptions from the client should be caught and returned as errors."""
        mock_client.task.builder = MagicMock(side_effect=Exception("API error"))

        with patch(
            "ticktick_mcp.tools.task_tools.TickTickClientSingleton.get_client",
            return_value=mock_client,
        ):
            result = run(ticktick_create_task(title="Test"))

        parsed = json.loads(result)
        assert "error" in parsed
