"""In-process dispatch of an MCP tool to its REST route.

A tool never touches the database itself. It builds a fresh ``WSGIRequest``, resolves the route's URL and calls the
view function that Django would call. The route's own auth class, scopes, permissions, throttles, validation and
schemas therefore all apply, exactly as for a REST client holding the same token.
"""

import io
import json
import typing as t
import uuid
from dataclasses import dataclass
from urllib.parse import unquote, unquote_to_bytes, urlencode

import structlog
from django.contrib.auth.models import AnonymousUser
from django.core.handlers.wsgi import WSGIRequest
from django.db import transaction
from django.http import HttpRequest
from django.http.response import HttpResponseBase
from django.urls import get_resolver, resolve, reverse
from django.urls.converters import UUIDConverter
from ninja.operation import PathView

from common.client_ip import get_client_ip
from geo.ip2 import LazyGeoPoint

logger = structlog.get_logger(__name__)

# Dropped from every sub-request: a session cookie must never authenticate a tool call.
# A conditional header of the outer /mcp request must never reach a sub-request: only a tool argument sets it.
_ALWAYS_DROP = frozenset({"HTTP_COOKIE", "HTTP_IF_MATCH", "HTTP_IF_NONE_MATCH"})


@dataclass(frozen=True)
class DispatchResult:
    """The status and the parsed JSON body (``None`` for 204 or an empty body) of a dispatched route."""

    status: int
    data: t.Any
    etag: str | None = None


def _placeholder_kwargs(url_name: str) -> dict[str, t.Any]:
    """Dummy path kwargs that make ``api:<url_name>`` reversible, for reading a route's structure."""
    _prefix, namespace_resolver = get_resolver().namespace_dict["api"]
    for possibilities, _pattern, _defaults, converters in namespace_resolver.reverse_dict.getlist(url_name):
        for _result, params in possibilities:
            return {p: str(uuid.UUID(int=0)) if isinstance(converters.get(p), UUIDConverter) else "1" for p in params}
    raise LookupError(f"api:{url_name} is not a route")


def path_view_for(url_name: str) -> PathView:
    """Return the ninja ``PathView`` behind ``api:<url_name>``.

    ninja's view function is a closure over its ``PathView``; reading the closure is the only handle on the
    operations (HTTP methods, operationIds) of a route.

    Raises:
        LookupError: The URL name does not resolve to a ninja route.
    """
    func = resolve(reverse(f"api:{url_name}", kwargs=_placeholder_kwargs(url_name))).func
    for cell in func.__closure__ or ():
        if isinstance(cell.cell_contents, PathView):
            return cell.cell_contents
    raise LookupError(f"api:{url_name} is not a ninja route")


def route_methods(url_name: str) -> frozenset[str]:
    """Return the HTTP methods the route accepts."""
    return frozenset(m for op in path_view_for(url_name).operations for m in op.methods)


def operation_id(url_name: str, method: str) -> str:
    """Return the stable OpenAPI operationId of ``method`` on the route."""
    for op in path_view_for(url_name).operations:
        if method in op.methods:
            return str(op.operation_id)
    raise LookupError(f"api:{url_name} has no {method} operation")


def _build_environ(
    outer: HttpRequest,
    *,
    method: str,
    path: str,
    query: str,
    body: bytes,
    anonymous: bool,
    headers: t.Mapping[str, str] | None = None,
    content_type: str = "application/json",
) -> dict[str, t.Any]:
    environ = {k: v for k, v in outer.META.items() if k not in _ALWAYS_DROP}
    if anonymous:
        environ.pop("HTTP_AUTHORIZATION", None)
    environ.update(
        {
            "REQUEST_METHOD": method,
            "PATH_INFO": path,
            "SCRIPT_NAME": "",
            "QUERY_STRING": query,
            "CONTENT_TYPE": content_type,
            "CONTENT_LENGTH": str(len(body)),
            "wsgi.input": io.BytesIO(body),
        }
    )
    for name, value in (headers or {}).items():
        environ["HTTP_" + name.upper().replace("-", "_")] = value
    return environ


def _parse(response: HttpResponseBase) -> t.Any:
    """Parse a route's JSON body. 204 and empty bodies give ``None``; a non-JSON body gets a generic detail."""
    content = t.cast(bytes, getattr(response, "content", b""))
    if not content:
        return None
    try:
        return json.loads(content)
    except ValueError:
        # Status and size only: the body can hold a stack trace or data of the organizer.
        logger.warning("mcp_non_json_route_response", status=response.status_code, body_length=len(content))
        return {"detail": "The route returned a non-JSON response."}


def _form_encode(body: t.Mapping[str, t.Any]) -> bytes:
    """Form-encode ``body``: lists become repeated keys, booleans ``true``/``false``, ``None`` is left out."""
    pairs: list[tuple[str, str]] = []
    for key, value in body.items():
        for item in value if isinstance(value, list) else [value]:
            if item is None:
                continue
            pairs.append((key, str(item).lower() if isinstance(item, bool) else str(item)))
    return urlencode(pairs).encode()


def dispatch(
    outer: HttpRequest,
    *,
    url_name: str,
    method: str,
    path_kwargs: t.Mapping[str, t.Any],
    query: t.Mapping[str, t.Any],
    body: t.Mapping[str, t.Any] | None,
    anonymous: bool,
    write: bool = False,
    headers: t.Mapping[str, str] | None = None,
    form: bool = False,
) -> DispatchResult:
    """Run the REST route ``api:<url_name>`` in process and return its JSON result.

    Args:
        outer: The real ``/mcp`` request, already authenticated. Its headers (``Authorization``, client IP)
            are copied; its cookies are not.
        url_name: The route's URL name inside the ``api`` namespace.
        method: The HTTP method of the route.
        path_kwargs: The route's path parameters.
        query: Query parameters. Lists become repeated keys.
        body: The JSON body, or ``None`` for no body.
        anonymous: Drop the ``Authorization`` header, so the route sees an anonymous caller.
        write: Run inside ``transaction.atomic()``. A 5xx answer rolls it back, like ``ATOMIC_REQUESTS`` does for
            REST.
        headers: Extra request headers for the sub-request (for example ``If-Match``).
        form: Send ``body`` form-encoded (for a ``Form[...]`` route) instead of as JSON.

    Returns:
        The route's status and parsed JSON body.
    """
    # ``reverse`` percent-quotes the path kwargs; a WSGI server hands the view the UNQUOTED ``PATH_INFO``.
    # WSGI carries PATH_INFO as the UTF-8 bytes decoded as latin-1 (PEP 3333); WSGIRequest decodes it back.
    raw = reverse(f"api:{url_name}", kwargs=dict(path_kwargs))
    path = unquote(raw)
    match = resolve(path)
    wsgi_path = unquote_to_bytes(raw).decode("iso-8859-1")
    if form:
        payload = _form_encode(body or {})
    else:
        payload = json.dumps(body).encode() if body is not None else b""
    environ = _build_environ(
        outer,
        method=method,
        path=wsgi_path,
        query=urlencode(query, doseq=True),
        body=payload,
        anonymous=anonymous,
        headers=headers,
        content_type="application/x-www-form-urlencoded" if form else "application/json",
    )
    sub = WSGIRequest(environ)
    sub.user = AnonymousUser()
    # ``GeoPointMiddleware`` set this on the outer request; ninja controllers read it (``user_location()``).
    location = getattr(outer, "user_location", None)
    if location is None:
        location = LazyGeoPoint(get_client_ip(sub))
    sub.user_location = location  # type: ignore[attr-defined]
    if not anonymous:
        # Python attribute on a request this function built: no header, parameter or environ entry can set it.
        # ``ScopedJWTAuth`` skips only DOT's audience check for it (see ``_access_token_from_mcp_dispatch``).
        sub._mcp_dispatch_token = outer._oauth_access_token  # type: ignore[attr-defined]
    if write:
        with transaction.atomic():
            response = match.func(sub, *match.args, **match.kwargs)
            if response.status_code >= 500:
                transaction.set_rollback(True)
    else:
        response = match.func(sub, *match.args, **match.kwargs)
    return DispatchResult(status=response.status_code, data=_parse(response), etag=response.headers.get("ETag"))
