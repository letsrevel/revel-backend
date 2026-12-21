"""JSON-RPC protocol behaviour of ``POST /mcp``."""

import json
import typing as t

import pytest
import structlog
from django.conf import settings

from mcp_server import tools, views
from mcp_server.tests.conftest import McpClient

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize("version", ["2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"])
def test_initialize_echoes_supported_version(mcp: McpClient, version: str) -> None:
    result = mcp.rpc("initialize", {"protocolVersion": version})["result"]
    assert result["protocolVersion"] == version
    assert result["capabilities"] == {"tools": {"listChanged": False}}
    icons = result["serverInfo"].pop("icons")
    assert result["serverInfo"] == {"name": "revel", "title": "Revel", "version": settings.VERSION}
    assert [icon["src"].rsplit("/static/", 1)[1] for icon in icons] == [path for path, _, _ in views.ICONS]
    assert result["instructions"] == tools.INSTRUCTIONS


@pytest.mark.parametrize("version", ["1999-01-01", None, 7, [], {}])
def test_initialize_falls_back_to_latest(mcp: McpClient, version: t.Any) -> None:
    params = {} if version is None else {"protocolVersion": version}
    assert mcp.rpc("initialize", params)["result"]["protocolVersion"] == "2025-11-25"


def test_ping(mcp: McpClient) -> None:
    assert mcp.rpc("ping") == {"jsonrpc": "2.0", "id": 1, "result": {}}


def test_tools_list_shape_and_annotations(mcp: McpClient) -> None:
    listed = {tool["name"]: tool for tool in mcp.rpc("tools/list")["result"]["tools"]}
    assert set(listed) == {tool.name for tool in tools.TOOLS}
    for tool in listed.values():
        assert {"name", "title", "description", "inputSchema", "annotations"} <= set(tool)
        assert tool["inputSchema"]["type"] == "object"
        assert tool["annotations"]["openWorldHint"] is False
    assert listed["list_my_organizations"]["annotations"]["readOnlyHint"] is True
    publish = listed["publish_event"]
    assert publish["annotations"] == {
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    }
    props = publish["inputSchema"]["properties"]
    assert "confirm" in props
    assert "status" not in props  # fixed, so removed from the schema
    assert publish["inputSchema"]["required"] == ["event_id"]


def test_unknown_method(mcp: McpClient) -> None:
    body = mcp.rpc("nope/nothing")
    assert body["error"]["code"] == -32601


def test_bad_params_type(mcp: McpClient) -> None:
    assert mcp.rpc("tools/call", {"name": 3})["error"]["code"] == -32602
    response = mcp.raw({"jsonrpc": "2.0", "id": 1, "method": "ping", "params": [1]})
    assert response.json()["error"]["code"] == -32602


def test_unknown_tool_is_invalid_params(mcp: McpClient) -> None:
    assert mcp.rpc("tools/call", {"name": "nope"})["error"]["code"] == -32602


def test_parse_error(mcp: McpClient) -> None:
    response = mcp.raw("{not json")
    assert response.status_code == 200
    assert response.json() == {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}


def test_batch_is_refused(mcp: McpClient) -> None:
    response = mcp.raw([{"jsonrpc": "2.0", "id": 1, "method": "ping"}])
    body = response.json()
    assert body["id"] is None
    assert body["error"] == {"code": -32600, "message": "Batching is not supported"}


@pytest.mark.parametrize("message", [{"id": 1, "method": "ping"}, {"jsonrpc": "2.0", "id": 1}, 5, "x"])
def test_invalid_request(mcp: McpClient, message: t.Any) -> None:
    assert mcp.raw(json.dumps(message)).json()["error"]["code"] == -32600


def test_notification_gets_202(mcp: McpClient) -> None:
    response = mcp.raw({"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert response.status_code == 202
    assert response.content == b""


def test_client_response_gets_202(mcp: McpClient) -> None:
    response = mcp.raw({"jsonrpc": "2.0", "id": 9, "result": {}})
    assert response.status_code == 202
    assert response.content == b""


@pytest.mark.parametrize("method", ["get", "delete", "put"])
def test_non_post_is_405(mcp: McpClient, method: str) -> None:
    response = getattr(mcp.client, method)("/mcp", **mcp.headers)
    assert response.status_code == 405
    assert response["Allow"] == "POST"


def test_session_header_is_ignored(mcp: McpClient) -> None:
    response = mcp.raw({"jsonrpc": "2.0", "id": 1, "method": "ping"}, HTTP_MCP_SESSION_ID="whatever")
    assert response.json()["result"] == {}


def test_internal_error_has_no_detail(mcp: McpClient, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*args: t.Any, **kwargs: t.Any) -> t.Any:
        raise RuntimeError("secret detail")

    monkeypatch.setattr(tools, "execute", boom)
    body = mcp.rpc("tools/call", {"name": "list_my_organizations"})
    assert body["error"] == {"code": -32603, "message": "Internal error"}


def test_post_without_trailing_slash_does_not_redirect(mcp: McpClient) -> None:
    assert mcp.raw({"jsonrpc": "2.0", "id": 1, "method": "ping"}).status_code == 200


@pytest.mark.parametrize("params", [False, 0, "", []])
def test_falsy_non_object_params_are_invalid(mcp: McpClient, params: t.Any) -> None:
    response = mcp.raw({"jsonrpc": "2.0", "id": 1, "method": "ping", "params": params})
    assert response.json()["error"]["code"] == -32602


@pytest.mark.parametrize("arguments", [[], 0, False, ""])
def test_falsy_non_object_arguments_are_invalid(mcp: McpClient, arguments: t.Any) -> None:
    body = mcp.rpc("tools/call", {"name": "list_my_organizations", "arguments": arguments})
    assert body["error"]["code"] == -32602


@pytest.mark.parametrize("msg_id", [{}, True, None, []])
def test_invalid_id_is_refused_and_the_tool_does_not_run(
    mcp: McpClient, monkeypatch: pytest.MonkeyPatch, msg_id: t.Any
) -> None:
    calls: list[t.Any] = []
    monkeypatch.setattr(tools, "execute", lambda *a, **k: calls.append(a))
    message = {"jsonrpc": "2.0", "id": msg_id, "method": "tools/call", "params": {"name": "create_event"}}
    response = mcp.raw(message)
    assert response.json()["error"]["code"] == -32600
    assert calls == []


def test_unsupported_protocol_header_is_400(mcp: McpClient) -> None:
    response = mcp.raw({"jsonrpc": "2.0", "id": 1, "method": "ping"}, HTTP_MCP_PROTOCOL_VERSION="1999-01-01")
    assert response.status_code == 400
    assert response.json()["error"]["code"] == -32600


def test_unsupported_protocol_header_is_logged_bounded(mcp: McpClient) -> None:
    with structlog.testing.capture_logs() as logs:
        mcp.raw({"jsonrpc": "2.0", "id": 1, "method": "ping"}, HTTP_MCP_PROTOCOL_VERSION="x" * 500)
    refused = [log for log in logs if log["event"] == "mcp_protocol_version_refused"]
    assert len(refused) == 1
    assert refused[0]["version"] == "x" * 64
    assert refused[0]["method"] == "ping"
    assert refused[0]["log_level"] == "warning"


@pytest.mark.parametrize("header", ["1999-01-01", "2026-07-28", "garbage"])
@pytest.mark.parametrize(
    ("asked", "expected"),
    [("2026-07-28", "2025-11-25"), ("2025-03-26", "2025-03-26"), ("2024-11-05", "2024-11-05")],
)
def test_initialize_negotiates_despite_an_unsupported_protocol_header(
    mcp: McpClient, header: str, asked: str, expected: str
) -> None:
    """The header cannot refuse `initialize`: the body version is negotiated (echoed if supported, else latest)."""
    message = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": asked}}
    response = mcp.raw(message, HTTP_MCP_PROTOCOL_VERSION=header)
    assert response.status_code == 200
    assert response.json()["result"]["protocolVersion"] == expected


def test_invalid_tool_arguments_are_a_tool_result_not_a_protocol_error(mcp: McpClient) -> None:
    """MCP 2025-11-25 (SEP-1303): input validation errors are tool execution errors, so the model can correct itself."""
    body = mcp.rpc("tools/call", {"name": "list_my_events", "arguments": {"no_such_argument": 1}})
    assert "error" not in body
    assert body["result"]["isError"] is True


@pytest.mark.parametrize(
    "extra", [{}, {"HTTP_MCP_PROTOCOL_VERSION": "2025-11-25"}, {"HTTP_MCP_PROTOCOL_VERSION": "2025-06-18"}]
)
def test_supported_or_missing_protocol_header_is_ok(mcp: McpClient, extra: dict[str, str]) -> None:
    assert mcp.raw({"jsonrpc": "2.0", "id": 1, "method": "ping"}, **extra).status_code == 200


def test_deeply_nested_body_is_a_parse_error(mcp: McpClient) -> None:
    response = mcp.raw("[" * 100_000)
    assert response.status_code == 200
    assert response.json()["error"]["code"] == -32700


def test_origin_header_is_absent_for_server_to_server_hosts(mcp: McpClient) -> None:
    assert mcp.raw({"jsonrpc": "2.0", "id": 1, "method": "ping"}).status_code == 200


def test_allowed_origin_passes(mcp: McpClient, settings: t.Any) -> None:
    settings.CORS_ALLOW_ALL_ORIGINS = False
    settings.CORS_ALLOWED_ORIGINS = ["https://host.example"]
    for origin in ("https://host.example", "https://host.example/"):
        assert mcp.raw({"jsonrpc": "2.0", "id": 1, "method": "ping"}, HTTP_ORIGIN=origin).status_code == 200


def test_any_origin_passes_when_cors_allows_all(mcp: McpClient, settings: t.Any) -> None:
    settings.CORS_ALLOW_ALL_ORIGINS = True
    assert mcp.raw({"jsonrpc": "2.0", "id": 1, "method": "ping"}, HTTP_ORIGIN="https://any.example").status_code == 200


def test_other_origin_is_403_and_the_tool_does_not_run(
    mcp: McpClient, settings: t.Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.CORS_ALLOW_ALL_ORIGINS = False
    settings.CORS_ALLOWED_ORIGINS = ["https://host.example"]
    calls: list[t.Any] = []
    monkeypatch.setattr(tools, "execute", lambda *a, **k: calls.append(a))
    message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "list_my_organizations"}}
    with structlog.testing.capture_logs() as logs:
        response = mcp.raw(message, HTTP_ORIGIN="https://evil.example")
    assert response.status_code == 403
    assert calls == []
    refused = [e for e in logs if e["event"] == "mcp_origin_refused"]
    assert refused == [{"event": "mcp_origin_refused", "origin": "https://evil.example", "log_level": "warning"}]
