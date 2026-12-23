"""No request to TickTick waits for ever, and a write is never sent twice.

These drive the session the client is given against a loopback server, because
what is retried is decided inside ``urllib3``.
"""

import http.server
import threading
import time
from unittest.mock import MagicMock, patch

import pytest
import requests
from requests.adapters import HTTPAdapter

import ticktick_mcp.client as client_module
from ticktick_mcp.client import TickTickClientSingleton


@pytest.fixture
def session(tmp_path):
    """The session handed to ticktick-py, as the client is really built."""
    seen = {}

    def oauth(**kwargs):
        seen.update(kwargs)
        return MagicMock()

    with (
        patch.object(client_module, "OAuth2", oauth),
        patch.object(client_module, "TickTickClient", MagicMock()),
        patch.object(client_module, "dotenv_dir_path", tmp_path),
    ):
        TickTickClientSingleton._construct_client()
    seen["session"].trust_env = False
    return seen["session"]


@pytest.fixture
def server():
    """Counts what reaches it and answers with the status in the path, or 502."""

    class Handler(http.server.BaseHTTPRequestHandler):
        received = []

        def log_message(self, *args):
            pass

        def _answer(self):
            self.received.append(self.command)
            self.rfile.read(int(self.headers.get("content-length", 0)))
            self.send_response(int(self.path[1:] or 502))
            self.send_header("Retry-After", "2")
            self.send_header("content-length", "0")
            self.end_headers()

        do_GET = do_POST = _answer

    running = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=running.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{running.server_port}/", Handler.received
    running.shutdown()
    running.server_close()


@pytest.mark.parametrize("method", ["get", "post"])
def test_every_request_has_a_connect_and_a_read_limit(session, method):
    limits = []

    class Recorder(HTTPAdapter):
        def send(self, request, timeout=None, **kwargs):
            limits.append(timeout)
            raise requests.ConnectionError("recorded")

    session.mount("http://", Recorder())
    with pytest.raises(requests.ConnectionError):
        getattr(session, method)("http://ticktick.invalid/")

    assert limits == [(5, 30)]


def test_a_write_answered_with_an_error_is_not_sent_again(session, server):
    url, received = server
    assert session.post(url, json={}).status_code == 502
    assert received == ["POST"]


@pytest.mark.parametrize("status", [413, 429, 503])
def test_a_server_that_asks_for_a_wait_is_not_waited_for(session, server, status):
    """urllib3 sleeps for as long as the answer says, and would do it here on
    the event loop, holding every other tool call."""
    url, received = server
    started = time.monotonic()
    assert session.get(f"{url}{status}").status_code == status
    assert time.monotonic() - started < 1
    assert received == ["GET"]


@pytest.mark.parametrize("scheme", ["http", "https"])
def test_neither_scheme_waits(session, scheme):
    """The server here speaks only ``http``, and TickTick only ``https``."""
    retries = session.get_adapter(f"{scheme}://ticktick.invalid/").max_retries
    assert retries.respect_retry_after_header is False


def test_a_read_is_tried_again_once(session, server):
    url, received = server
    with pytest.raises(requests.RequestException):
        session.get(url)
    assert received == ["GET", "GET"]
