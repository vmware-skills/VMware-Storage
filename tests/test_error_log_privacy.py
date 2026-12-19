"""Installed module handlers must not log exception text or chained causes."""
import asyncio
import inspect
import logging
import ssl

import pytest
from pyVmomi import vim

from vmware_storage.mcp_server import server

MARKER = "synthetic-credential-sentinel-TA2854"


@pytest.mark.parametrize("exc_type", [RuntimeError, ssl.SSLError, vim.fault.InvalidLogin])
def test_safe_error_omits_exception_and_cause(caplog, exc_type):
    error = exc_type(msg=MARKER) if exc_type is vim.fault.InvalidLogin else exc_type(MARKER)
    with caplog.at_level(logging.ERROR, logger=server.logger.name):
        try:
            try:
                raise RuntimeError(MARKER)
            except RuntimeError as cause:
                raise error from cause
        except Exception as exc:
            reply = server._safe_error(exc, "list_all_datastores")
    assert MARKER not in reply
    assert MARKER not in caplog.text
    assert len(caplog.records) == 1
    record = caplog.records[0]
    assert record.exc_info is None
    assert "list_all_datastores" in record.getMessage()
    assert exc_type.__name__ in record.getMessage()


def _tools():
    names = [t.name for t in asyncio.run(server.mcp.list_tools())]
    assert names
    return names


@pytest.mark.parametrize("tool, target", [(t, None) for t in _tools()] +
                         [("list_cached_images", "synthetic-target")])
def test_tool_handlers_log_once_without_raw_error(tool, target, monkeypatch, caplog):
    rows = []

    class Recorder:
        def log(self, **kwargs):
            rows.append(kwargs)

    def fail(*args, **kwargs):
        raise RuntimeError(MARKER)

    monkeypatch.setattr("vmware_policy.guard.get_engine", lambda: Recorder())
    from vmware_storage import object_store
    monkeypatch.setattr(object_store, "_request", fail)
    monkeypatch.setattr(server, "_get_connection", fail)
    monkeypatch.setattr(server, "_get_conn_mgr", fail)
    monkeypatch.setattr(server.datastore_browser, "list_images", fail)
    fn = getattr(server, tool)
    kwargs = {name: "synthetic-object" for name, p in inspect.signature(fn).parameters.items()
              if p.default is inspect.Parameter.empty}
    kwargs["target"] = target
    with caplog.at_level(logging.ERROR, logger=server.logger.name):
        result = fn(**kwargs)
    assert isinstance(result, dict) and result.get("error"), tool
    assert MARKER not in str(result)
    assert MARKER not in caplog.text
    records = [r for r in caplog.records if r.name == server.logger.name]
    assert len(records) == 1, tool
    assert records[0].exc_info is None
    assert tool in records[0].getMessage()
    assert "RuntimeError" in records[0].getMessage()
    assert rows and rows[-1]["status"] == "error", tool


def test_audit_warning_does_not_repeat_exception_text(monkeypatch, caplog):
    def fail(**kwargs):
        raise RuntimeError(MARKER)
    monkeypatch.setattr(server._audit, "log", fail)
    with caplog.at_level(logging.WARNING, logger=server.logger.name):
        server._safe_audit(operation="synthetic-operation")
    assert MARKER not in caplog.text
    assert "RuntimeError" in caplog.text
    assert "operation succeeded" in caplog.text
