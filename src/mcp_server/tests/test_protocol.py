"""JSON-RPC protocol behaviour of ``POST /mcp``."""

import json
import typing as t

import pytest
from django.conf import settings

from mcp_server import tools
from mcp_server.tests.conftest import McpClient

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize("version", ["2025-06-18", "2025-03-26", "2024-11-05"])
def test_initialize_echoes_supported_version(mcp: McpClient, version: str) -> None:
    result = mcp.rpc("initialize", {"protocolVersion": version})["result"]
    assert result["protocolVersion"] == version
    assert result["capabilities"] == {"tools": {"listChanged": False}}
    assert result["serverInfo"] == {"name": "revel", "title": "Revel", "version": settings.VERSION}
    assert result["instructions"] == tools.INSTRUCTIONS


@pytest.mark.parametrize("version", ["1999-01-01", None, 7])
def test_initialize_falls_back_to_latest(mcp: McpClient, version: t.Any) -> None:
    params = {} if version is None else {"protocolVersion": version}
    assert mcp.rpc("initialize", params)["result"]["protocolVersion"] == "2025-06-18"


def test_ping(mcp: McpClient) -> None:
    assert mcp.rpc("ping") == {"jsonrpc": "2.0", "id": 1, "result": {}}


def test_tools_list_shape_and_annotations(mcp: McpClient) -> None:
    listed = {tool["name"]: tool for tool in mcp.rpc("tools/list")["result"]["tools"]}
    assert set(listed) == {"list_my_organizations", "search_public_events", "publish_event"}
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
