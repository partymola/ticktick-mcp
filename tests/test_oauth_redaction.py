"""A failed OAuth exchange must not disclose the client secret or the code.

``ticktick-py`` sends both in the query string, so ``requests`` puts them in
its error and ``urllib3`` in its warnings. These drive the real libraries
against a loopback port, because the text to redact is theirs.
"""

import asyncio
import http.server
import json
import logging
import socket
import threading
from contextlib import contextmanager
from unittest.mock import patch

import pytest
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

import ticktick_mcp.client as client_module
from ticktick_mcp import cli
from ticktick_mcp.client import TickTickClientSingleton
from ticktick_mcp.helpers import _original_require_ticktick_client

SECRET = "fake+secret/with&odd=chars"
CODE = "FAKECODE"
LEAKS = ("fake+secret", "fake%2Bsecret", "odd=chars", "odd%3Dchars", CODE)


@pytest.fixture(autouse=True)
def _reset_singleton():
    def reset():
        TickTickClientSingleton._instance = None
        TickTickClientSingleton._last_failure_monotonic = None
        TickTickClientSingleton._last_error = None
        TickTickClientSingleton._last_status = None

    reset()
    yield
    reset()


@contextmanager
def _exchange_on(port, config_dir):
    """OAuth2 stands in for ticktick-py's token request."""

    def exchange(**_):
        session = requests.Session()
        session.trust_env = False
        session.mount("http://", HTTPAdapter(max_retries=Retry(total=1, backoff_factor=0)))
        session.post(
            f"http://127.0.0.1:{port}/oauth/token",
            params={"client_id": "fake-id", "client_secret": SECRET, "code": CODE, "scope": "x"},
        )

    with (
        patch.object(client_module, "OAuth2", exchange),
        patch.object(client_module, "dotenv_dir_path", config_dir),
    ):
        yield


@pytest.fixture
def failing_exchange(tmp_path):
    """The request goes to a port nobody holds."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    with _exchange_on(port, tmp_path):
        yield


class _MalformedHeader(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        self.wfile.write(b"HTTP/1.1 200 OK\r\nno colon here\r\nContent-Length: 0\r\n\r\n")


@pytest.fixture
def malformed_reply(tmp_path):
    """The request succeeds, and urllib3 logs its URL over a header it cannot parse."""
    with http.server.HTTPServer(("127.0.0.1", 0), _MalformedHeader) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        with _exchange_on(server.server_port, tmp_path):
            yield
        server.shutdown()


def _assert_clean(text):
    assert "/oauth/token" in text, "the failure under test never reached this text"
    for leak in LEAKS:
        assert leak not in text


def test_the_stored_error_is_redacted_and_still_says_what_failed(failing_exchange):
    assert TickTickClientSingleton.get_client() is None
    error = TickTickClientSingleton.last_error()
    _assert_clean(error)
    assert "client_id=fake-id" in error
    assert "scope=x" in error


def test_the_tool_reply_is_redacted(failing_exchange):
    @_original_require_ticktick_client
    async def tool():
        raise AssertionError("no client, so the tool must not run")

    _assert_clean(json.loads(asyncio.run(tool()))["error"])


def test_the_auth_command_prints_no_secret(failing_exchange, capsys):
    assert cli._run_auth() == 1
    _assert_clean(capsys.readouterr().err)


def test_the_log_is_redacted_traceback_and_retry_warnings_included(failing_exchange, caplog):
    with caplog.at_level(logging.DEBUG):
        TickTickClientSingleton.get_client()

    loggers = {r.name for r in caplog.records if "/oauth/token" in r.getMessage()}
    assert {"urllib3.connectionpool", "urllib3.util.retry", "ticktick_mcp.client"} <= loggers
    assert "Traceback" in caplog.text
    assert "requests.exceptions.ConnectionError: " in caplog.text
    _assert_clean(caplog.text)
    # A handler that formats exceptions itself would print the original.
    assert not [r for r in caplog.records if r.name == "ticktick_mcp.client" and r.exc_info]


def test_a_reply_with_a_malformed_header_logs_no_secret(malformed_reply, caplog):
    with caplog.at_level(logging.DEBUG):
        TickTickClientSingleton.get_client()

    assert "Failed to parse headers" in caplog.text
    _assert_clean(caplog.text)


@pytest.mark.parametrize(
    "text", ["status_code=429", "zipcode=NW1", "Could Not Complete Request (HTTP 429)"]
)
def test_only_the_two_parameters_are_redacted(text):
    assert client_module._redact(text) == text
