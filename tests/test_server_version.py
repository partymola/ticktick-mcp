"""The server names its own version when a client connects."""

import importlib
import sys
from importlib.metadata import version

import ticktick_mcp


def test_the_server_reports_the_package_version(monkeypatch):
    # The conftest's instance is a mock; import the real one, and put both
    # places the import writes back afterwards.
    monkeypatch.setattr(ticktick_mcp, "mcp_instance", None, raising=False)
    monkeypatch.delitem(sys.modules, "ticktick_mcp.mcp_instance")
    real = importlib.import_module("ticktick_mcp.mcp_instance")
    assert real.mcp.version == version("ticktick-mcp")
