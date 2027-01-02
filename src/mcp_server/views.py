"""``POST /mcp``: a stateless MCP server (JSON-RPC 2.0, streamable HTTP, plain JSON responses).

One JSON-RPC message per request. No SSE, no sessions (``Mcp-Session-Id`` is ignored), no batching (removed in
the 2025-06-18 revision). Sync only (ADR-0000).
"""

import json
import time
import typing as t

import structlog
from django.conf import settings
from django.http import HttpRequest, HttpResponse, HttpResponseNotFound, JsonResponse
from django.views.decorators.csrf import csrf_exempt

from common.authentication import OAuthPrincipal
from common.exception_logging import error_summary, traceback_without_text
from common.throttling import McpIPThrottle, McpUserThrottle
from mcp_server import auth, tools
from oauth.utils import oauth_provider_enabled

logger = structlog.get_logger(__name__)

LATEST_PROTOCOL = "2025-11-25"
SUPPORTED_PROTOCOLS = frozenset({"2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"})
_LOGGED_VERSION_CHARS = 64
PARSE_ERROR, INVALID_REQUEST, METHOD_NOT_FOUND, INVALID_PARAMS, INTERNAL_ERROR = -32700, -32600, -32601, -32602, -32603
_RETRY_AFTER_FALLBACK_SECONDS = 60
#: The connector icon (``serverInfo.icons``, MCP 2025-11-25). Static files with fixed names under ``mcp_server/static``:
#: WhiteNoise serves them under these names too, not only under the hashed manifest names.
ICONS: tuple[tuple[str, str, str], ...] = (
    ("mcp/revel-icon-512.png", "image/png", "512x512"),
    ("mcp/revel-icon-192.png", "image/png", "192x192"),
    ("mcp/revel-icon.svg", "image/svg+xml", "any"),
)


class RpcError(Exception):
    """A JSON-RPC error to send back."""

    def __init__(self, code: int, message: str) -> None:
        """Keep the code and the message."""
        super().__init__(message)
        self.code = code
        self.message = message


def _error(msg_id: t.Any, code: int, message: str) -> dict[str, t.Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


def _icons() -> list[dict[str, t.Any]]:
    base = f"{settings.BASE_URL.rstrip('/')}/{settings.STATIC_URL.strip('/')}/"
    return [{"src": base + path, "mimeType": mime, "sizes": [size]} for path, mime, size in ICONS]


def _initialize(request: HttpRequest, params: dict[str, t.Any], principal: OAuthPrincipal) -> dict[str, t.Any]:
    asked = params.get("protocolVersion")
    supported = isinstance(asked, str) and asked in SUPPORTED_PROTOCOLS
    return {
        "protocolVersion": asked if supported else LATEST_PROTOCOL,
        "capabilities": {"tools": {"listChanged": False}},
        "serverInfo": {"name": "revel", "title": "Revel", "version": settings.VERSION, "icons": _icons()},
        "instructions": tools.INSTRUCTIONS,
    }


def _tools_list(request: HttpRequest, params: dict[str, t.Any], principal: OAuthPrincipal) -> dict[str, t.Any]:
    return {"tools": [tool.listing() for tool in tools.visible_tools()]}


def _tools_call(request: HttpRequest, params: dict[str, t.Any], principal: OAuthPrincipal) -> dict[str, t.Any]:
    name = params.get("name")
    if not isinstance(name, str):
        raise RpcError(INVALID_PARAMS, "`name` is missing or not a string")
    tool = tools.find_tool(name)
    if tool is None:
        raise RpcError(INVALID_PARAMS, f"Unknown tool: {name}")
    arguments = params.get("arguments")
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        raise RpcError(INVALID_PARAMS, "`arguments` must be an object")
    started = time.monotonic()

    def audit(status: int | None, *, is_error: bool, preview: bool) -> None:
        # Never log the arguments or the result: both can hold the organizer's data.
        logger.info(
            "mcp_tool_call",
            tool=tool.name,
            client_id=principal.client_id,
            user_id=str(request.user.pk),
            status=status,
            is_error=is_error,
            preview=preview,
            duration_ms=round((time.monotonic() - started) * 1000),
        )

    try:
        outcome = tools.execute(request, tool, arguments)
    except Exception:
        audit(None, is_error=True, preview=False)
        raise
    audit(outcome.status, is_error=outcome.is_error, preview=outcome.preview)
    return tools.tool_result(outcome.result, outcome.is_error)


Handler = t.Callable[[HttpRequest, dict[str, t.Any], OAuthPrincipal], dict[str, t.Any]]
METHODS: dict[str, Handler] = {
    "initialize": _initialize,
    "ping": lambda request, params, principal: {},
    "tools/list": _tools_list,
    "tools/call": _tools_call,
}


def _throttled(throttle: McpIPThrottle | McpUserThrottle, request: HttpRequest) -> HttpResponse | None:
    if throttle.allow_request(request):
        return None
    wait = throttle.wait()
    response = JsonResponse({"detail": "Too many requests."}, status=429)
    response["Retry-After"] = str(int(_RETRY_AFTER_FALLBACK_SECONDS if wait is None else wait))
    return response


def _envelope_problem(message: t.Any) -> HttpResponse | None:
    """The response for a message that is not a request (batch, answer, notification, malformed), else ``None``."""
    if isinstance(message, list):
        return JsonResponse(_error(None, INVALID_REQUEST, "Batching is not supported"))
    if isinstance(message, dict) and "method" not in message and ("result" in message or "error" in message):
        return HttpResponse(status=202)  # a client's answer to a server request: nothing to say back
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0" or not isinstance(message.get("method"), str):
        msg_id = message.get("id") if isinstance(message, dict) else None
        return JsonResponse(_error(msg_id, INVALID_REQUEST, "Invalid JSON-RPC request"))
    if "id" not in message:
        return HttpResponse(status=202)  # notification
    msg_id = message["id"]
    if isinstance(msg_id, bool) or not isinstance(msg_id, (str, int)):
        return JsonResponse(_error(None, INVALID_REQUEST, "Invalid request id"))
    return None


def _handle(request: HttpRequest, message: t.Any, principal: OAuthPrincipal) -> HttpResponse:
    """Answer one decoded JSON-RPC message."""
    if (early := _envelope_problem(message)) is not None:
        return early
    msg_id, method = message["id"], message["method"]
    params = message.get("params")
    if params is None:
        params = {}
    try:
        if not isinstance(params, dict):
            raise RpcError(INVALID_PARAMS, "`params` must be an object")
        handler = METHODS.get(method)
        if handler is None:
            raise RpcError(METHOD_NOT_FOUND, f"Unknown method: {method}")
        if method == "tools/call" and (limited := _throttled(McpUserThrottle(), request)) is not None:
            return limited
        payload = {"jsonrpc": "2.0", "id": msg_id, "result": handler(request, params, principal)}
        return JsonResponse(payload, json_dumps_params={"separators": (",", ":")})
    except RpcError as exc:
        return JsonResponse(_error(msg_id, exc.code, exc.message))
    except Exception as exc:
        logger.error(
            "mcp_internal_error", method=method, error=error_summary(exc), exception=traceback_without_text(exc)
        )
        return JsonResponse(_error(msg_id, INTERNAL_ERROR, "Internal error"))


def _origin_allowed(request: HttpRequest) -> bool:
    """DNS-rebinding guard (MCP 2025-06-18): no ``Origin`` passes; else it must be a CORS-allowed origin."""
    origin = request.headers.get("Origin")
    if origin is None:
        return True  # server-to-server MCP hosts send none
    allowed = getattr(settings, "CORS_ALLOWED_ORIGINS", [])
    return bool(settings.CORS_ALLOW_ALL_ORIGINS) or origin.rstrip("/") in {o.rstrip("/") for o in allowed}


@csrf_exempt
def mcp_view(request: HttpRequest) -> HttpResponse:
    """The ``/mcp`` endpoint (``csrf_exempt``: bearer auth, no cookies)."""
    if not settings.MCP_ENABLED or not oauth_provider_enabled():
        return HttpResponseNotFound()
    if request.method != "POST":
        response = HttpResponse(status=405)
        response["Allow"] = "POST"
        return response
    if not _origin_allowed(request):
        # Only the origin (bounded): the first thing to check when a hosted client gets a 403.
        logger.warning("mcp_origin_refused", origin=request.headers.get("Origin", "")[:200])
        return HttpResponse(status=403)
    if (limited := _throttled(McpIPThrottle(), request)) is not None:
        return limited
    principal = auth.authenticate(request)
    if not isinstance(principal, OAuthPrincipal):
        return principal
    try:
        message = json.loads(request.body)
    except ValueError, RecursionError:
        return JsonResponse(_error(None, PARSE_ERROR, "Parse error"))
    version = request.headers.get("MCP-Protocol-Version")
    # `initialize` negotiates the version in its body (answered with our latest if unsupported), so the header
    # cannot refuse it. Any other request with an unsupported header gets the 400 the spec requires.
    is_initialize = isinstance(message, dict) and message.get("method") == "initialize"
    if version is not None and version not in SUPPORTED_PROTOCOLS and not is_initialize:
        method = message.get("method") if isinstance(message, dict) else None
        logger.warning(
            "mcp_protocol_version_refused",
            version=version[:_LOGGED_VERSION_CHARS],
            method=method[:_LOGGED_VERSION_CHARS] if isinstance(method, str) else None,
        )
        return JsonResponse(_error(None, INVALID_REQUEST, "Unsupported MCP-Protocol-Version"), status=400)
    return _handle(request, message, principal)
