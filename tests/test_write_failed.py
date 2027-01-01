"""A write that failed says whether it can be sent again.

Three answers, judged by what went wrong on the wire: never sent, refused, or
nobody knows. The errors here come from real sockets, because ``requests``
raises the same class for a connection never made and one lost after sending.
"""

import asyncio
import http.server
import json
import socket
import struct
import threading
import time
from unittest.mock import patch

import pytest
import requests
from urllib3.exceptions import ConnectTimeoutError, MaxRetryError

import ticktick_mcp.client as client_module
from ticktick_mcp.tools.task_tools import (
    ticktick_complete_task,
    ticktick_create_task,
    ticktick_delete_tasks,
    ticktick_get_by_id,
    ticktick_make_subtask,
    ticktick_move_task,
    update_task,
)
from ticktick_mcp.writes import WriteFailed, send

from .fake_account import FakeAccount, task


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        self.rfile.read(int(self.headers.get("content-length", 0)))
        kind = self.path.rsplit("/", 1)[1]
        if kind == "reset":
            linger = struct.pack("ii", 1, 0)
            self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, linger)
            self.connection.close()
        elif kind == "hang":
            time.sleep(1)
        else:
            self.send_response(302 if kind == "nowhere" else int(kind))
            if kind == "nowhere":
                self.send_header("location", "app://login")
            self.send_header("content-length", "0")
            self.end_headers()


@pytest.fixture(scope="module")
def server():
    running = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=running.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{running.server_port}/"
    running.shutdown()
    running.server_close()


@pytest.fixture(scope="module")
def closed():
    """An address nothing listens on."""
    with socket.socket() as held:
        held.bind(("127.0.0.1", 0))
        yield f"http://127.0.0.1:{held.getsockname()[1]}/"


def _post(url, **kwargs):
    """A write as the client makes one."""
    with patch.object(client_module, "_CONNECT_AND_READ_SECONDS", (5, 0.2)):
        session = client_module._new_session()
    session.trust_env = False
    client_module._augmented_check_status_code(session.post(url, json={}, **kwargs), "Failed")


def _outcome(write):
    with pytest.raises(WriteFailed) as caught:
        send(write)
    assert caught.value.reply["status"] == "error"
    return caught.value.reply["outcome"]


@pytest.mark.parametrize("status", [400, 401, 404, 429, 499])
def test_an_answer_that_blames_the_request_is_refused(server, status):
    assert _outcome(lambda: _post(f"{server}{status}")) == "refused"


@pytest.mark.parametrize("what", ["500", "502", "302", "reset", "hang"])
def test_a_request_that_reached_the_server_may_have_landed(server, what):
    assert _outcome(lambda: _post(f"{server}{what}")) == "unknown"


def test_a_connection_that_was_refused_sent_nothing(closed):
    assert _outcome(lambda: _post(closed)) == "not_sent"


def test_a_connection_that_timed_out_sent_nothing():
    cause = MaxRetryError(None, "/", ConnectTimeoutError(None, "timed out"))

    def write():
        raise requests.ConnectTimeout(cause)

    assert _outcome(write) == "not_sent"


def test_a_proxy_that_refused_the_connection_sent_nothing(closed):
    proxies = {"http": closed}
    assert _outcome(lambda: _post("http://ticktick.invalid/", proxies=proxies)) == "not_sent"


def test_a_proxy_that_dropped_the_request_may_have_passed_it_on(server):
    """urllib3 words this one as a failure to connect to the proxy too."""
    proxies = {"http": server}
    write = _outcome(lambda: _post("http://ticktick.invalid/reset", proxies=proxies))
    assert write == "unknown"


def test_an_error_that_says_nothing_is_unknown():
    def write():
        raise requests.ConnectionError

    assert _outcome(write) == "unknown"


@pytest.mark.parametrize("error", [ValueError, TypeError, KeyError])
def test_an_argument_the_library_refuses_is_not_a_failed_write(error):
    """It never got as far as a request, and its own words say why."""

    def write():
        raise error("The ID for the new project does not exist")

    with pytest.raises(error, match="does not exist"):
        send(write)


def test_an_answer_that_leads_nowhere_may_have_landed(server):
    """``requests`` calls a bad redirect a ``ValueError``, as it would a bad
    argument, but it can only know after the write was sent."""
    with pytest.raises(ValueError) as caught:
        _post(f"{server}nowhere")
    assert isinstance(caught.value, requests.RequestException)
    assert _outcome(lambda: _post(f"{server}nowhere")) == "unknown"


# --- through the tools -------------------------------------------------------


WRITES = {
    "create": lambda: ticktick_create_task(title="New", project_id="p1"),
    "update": lambda: update_task({"id": "t1", "title": "New"}),
    "complete": lambda: ticktick_complete_task("t1"),
    "delete": lambda: ticktick_delete_tasks(["t1"]),
    "move": lambda: ticktick_move_task("t1", "p2"),
    "make_subtask": lambda: ticktick_make_subtask("t2", "t1"),
}
LOST = requests.ReadTimeout("Read timed out.")
NEVER_SENT = requests.ConnectTimeout(MaxRetryError(None, "/", ConnectTimeoutError(None, "t")))
REFUSED = client_module.TickTickHTTPError("Failed (HTTP 404)", status=404)


def run(fake, call):
    with patch(
        "ticktick_mcp.tools.task_tools.TickTickClientSingleton.get_client", return_value=fake
    ):
        return json.loads(asyncio.run(call))


def failing(error, *tasks):
    fake = FakeAccount(*(tasks or (task(), task("t2"))))
    fake.write_error = error
    return fake


@pytest.mark.parametrize("name", sorted(WRITES))
@pytest.mark.parametrize(
    "error, outcome, advice",
    [
        (LOST, "unknown", "may have"),
        (REFUSED, "refused", "Nothing was changed"),
        (NEVER_SENT, "not_sent", "safe to try again"),
    ],
    ids=["unknown", "refused", "not_sent"],
)
def test_every_tool_says_which(name, error, outcome, advice):
    result = run(failing(error), WRITES[name]())
    assert result["outcome"] == outcome
    assert result["status"] == "error"
    assert advice in result["error"]
    assert str(error) in result["error"]


@pytest.mark.parametrize("name", sorted(WRITES))
def test_only_an_unknown_answer_asks_for_a_check(name):
    assert "before trying again" in run(failing(LOST), WRITES[name]())["error"]
    assert "before trying again" not in run(failing(REFUSED), WRITES[name]())["error"]


@pytest.mark.parametrize("status, wait", [(429, True), (404, False)])
def test_a_rate_limit_says_to_wait(status, wait):
    error = client_module.TickTickHTTPError("Failed", status=status)
    result = run(failing(error), WRITES["update"]())
    assert result["outcome"] == "refused"
    assert ("wait a few minutes before trying again" in result["error"]) is wait


def test_an_unknown_create_says_a_second_one_makes_a_second_task():
    error = run(failing(LOST), WRITES["create"]())["error"]
    assert "ticktick_filter_tasks" in error
    assert "second task" in error


def test_an_unknown_recurring_completion_names_the_date_to_look_for():
    """The task is open either way, so the caller needs the date it was on."""
    due = "2026-06-15T09:00:00.000+0000"
    recurring = task(repeatFlag="RRULE:FREQ=DAILY", dueDate=due)
    error = run(failing(LOST, recurring), WRITES["complete"]())["error"]
    assert due in error
    assert "skip" in error

    assert "no occurrence is left" in error


@pytest.mark.parametrize(
    "dates, looked_for",
    [
        ({"startDate": "2026-06-14T09:00:00.000+0000"}, "from 2026-06-14T09:00:00.000+0000"),
        ({}, "still there"),
    ],
)
def test_a_recurring_task_with_no_due_date_is_looked_for_another_way(dates, looked_for):
    recurring = task(repeatFlag="RRULE:FREQ=DAILY", **dates)
    error = run(failing(LOST, recurring), WRITES["complete"]())["error"]
    assert looked_for in error
    assert "None" not in error


def test_an_unknown_one_off_completion_does_not_speak_of_occurrences():
    error = run(failing(LOST), WRITES["complete"]())["error"]
    assert "skip" not in error
    assert "an empty answer means it was completed" in error


@pytest.mark.parametrize("listed", [True, False])
@pytest.mark.parametrize("error", [LOST, None], ids=["no answer", "an empty one, unsynced"])
def test_an_update_nobody_saw_is_looked_for_where_it_can_be_seen(listed, error):
    """A completed task always reads back empty."""
    fake = failing(error, task(status=0 if listed else 2))
    fake.empty_reply = fake.lost_after_write = True
    result = run(fake, update_task({"id": "t1", "projectId": "p1", "title": "New"}))
    said = result.get("error") or result["_verification_warnings"][0]
    assert ("ticktick_get_by_id" in said) is listed
    assert ("TickTick app" in said) is not listed


def test_a_read_after_an_unknown_write_refreshes():
    """It is the check the reply asks for, so it must not come from a copy
    taken before the write."""
    fake = failing(LOST)
    run(fake, WRITES["update"]())
    synced = fake.calls["sync"]
    run(fake, ticktick_get_by_id("t1"))
    assert fake.calls["sync"] == synced + 1
