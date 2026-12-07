"""The MCP tool registry.

Each tool maps to exactly ONE existing REST route (by ``url_name``) that ``dispatch`` runs in process. The input
schema of a tool is generated from the OpenAPI document of the API, so it can never drift from the route.

Hard rules (see the plan): a tool drops person data from its result (``Tool.drop``); a tool that notifies people,
goes public or opens sales has a ``confirm`` gate (``Tool.confirm``).
"""

import copy
import functools
import json
import typing as t
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

from django.conf import settings
from django.http import HttpRequest
from django.urls import NoReverseMatch

from mcp_server import budget
from mcp_server.dispatch import DispatchResult, dispatch, operation_id

INSTRUCTIONS = (
    "Revel is an event and ticketing platform. These tools let an organizer manage their organizations and "
    "events, and let anyone search public events.\n"
    "Organizer setup order: create_event makes a DRAFT event. Then add ticket tiers, then questionnaire "
    "definitions. Call publish_event last: it makes the event visible and purchasable.\n"
    "Confirm protocol: a tool that notifies people, goes public or opens sales does nothing at first. It returns "
    "a preview that says what will happen. Show this to the user. Call the same tool again with confirm=true "
    "only after the user agrees.\n"
    "The tools never return attendee personal data.\n"
    "Lists are paginated: pass page and page_size to get other pages."
)


@dataclass(frozen=True)
class Tool:
    """One MCP tool.

    Attributes:
        name: The tool name the model calls.
        title: Human title.
        description: What the tool does, for the model.
        url_name: The REST route (``api:<url_name>``) the tool runs.
        method: The HTTP method of that route (checked against ninja by the tests).
        path_params: Names of the route's path parameters.
        anonymous: Dispatch without the ``Authorization`` header.
        write: The tool changes data (hidden and refused while ``MCP_WRITE_TOOLS`` is off).
        destructive: MCP ``destructiveHint``.
        idempotent: MCP ``idempotentHint``.
        drop: Response keys removed at any depth (person data).
        fixed: Arguments forced to a value; removed from the input schema.
        hidden: Input fields removed from the schema and refused if sent.
        confirm: Returns the notice to show the user when confirmation is needed, else ``None``.
        preview: ``(url_name, path argument names)`` of a READ route dispatched with the same auth to enrich the
            confirmation preview.
    """

    name: str
    title: str
    description: str
    url_name: str
    method: str
    path_params: tuple[str, ...] = ()
    anonymous: bool = False
    write: bool = False
    destructive: bool = False
    idempotent: bool = False
    drop: frozenset[str] = frozenset()
    fixed: Mapping[str, t.Any] = field(default_factory=dict)
    hidden: frozenset[str] = frozenset()
    confirm: Callable[[dict[str, t.Any]], str | None] | None = None
    preview: tuple[str, tuple[str, ...]] | None = None

    def listing(self) -> dict[str, t.Any]:
        """The ``tools/list`` entry."""
        return {
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "inputSchema": input_schema(self),
            "annotations": {
                "readOnlyHint": not self.write,
                "destructiveHint": self.destructive,
                "idempotentHint": self.idempotent,
                "openWorldHint": False,
            },
        }


# --------------------------------------------------------------------------------------------------------------
# OpenAPI-derived schemas
# --------------------------------------------------------------------------------------------------------------

_REF_PREFIX = "#/components/schemas/"


@functools.cache
def _openapi() -> dict[str, t.Any]:
    from api.api import api

    return t.cast(dict[str, t.Any], api.get_openapi_schema())


@functools.cache
def _operations() -> dict[str, dict[str, t.Any]]:
    """OperationId -> OpenAPI operation object."""
    return {
        op["operationId"]: op
        for item in _openapi()["paths"].values()
        for method, op in item.items()
        if method in {"get", "post", "put", "patch", "delete"}
    }


def _components() -> dict[str, t.Any]:
    return t.cast(dict[str, t.Any], _openapi().get("components", {}).get("schemas", {}))


def _walk_refs(node: t.Any, found: set[str]) -> t.Any:
    """Rewrite component refs to local ``$defs`` refs; collect the names found."""
    if isinstance(node, dict):
        out: dict[str, t.Any] = {}
        for key, value in node.items():
            if key == "$ref" and isinstance(value, str) and value.startswith(_REF_PREFIX):
                name = value[len(_REF_PREFIX) :]
                found.add(name)
                out[key] = f"#/$defs/{name}"
            else:
                out[key] = _walk_refs(value, found)
        return out
    if isinstance(node, list):
        return [_walk_refs(item, found) for item in node]
    return node


def _with_defs(schema: dict[str, t.Any]) -> dict[str, t.Any]:
    """Return ``schema`` with refs rewritten and every referenced component copied into ``$defs``."""
    found: set[str] = set()
    out = _walk_refs(schema, found)
    defs: dict[str, t.Any] = {}
    queue = sorted(found)
    while queue:
        name = queue.pop()
        if name in defs:
            continue
        more: set[str] = set()
        defs[name] = _walk_refs(_components()[name], more)
        queue.extend(sorted(more - defs.keys()))
    if defs:
        out["$defs"] = defs
    return out


def _deref(schema: dict[str, t.Any]) -> dict[str, t.Any]:
    """Follow a top-level component ref (and the non-null member of an optional ``anyOf``)."""
    if "$ref" in schema and schema["$ref"].startswith(_REF_PREFIX):
        return _deref(_components()[schema["$ref"][len(_REF_PREFIX) :]])
    for key in ("anyOf", "oneOf"):
        members = [m for m in schema.get(key, []) if m.get("type") != "null"]
        if len(members) == 1 and "properties" not in schema:
            return _deref(members[0])
    return schema


@dataclass(frozen=True)
class _Spec:
    """The generated shape of a tool's inputs."""

    operation: dict[str, t.Any]
    properties: dict[str, dict[str, t.Any]]
    required: tuple[str, ...]
    #: argument name -> "path" | "query" | "body"
    location: dict[str, str]
    has_body: bool


@functools.cache
def _spec(url_name: str, method: str) -> _Spec:
    op = _operations()[operation_id(url_name, method.upper())]
    properties: dict[str, dict[str, t.Any]] = {}
    required: list[str] = []
    location: dict[str, str] = {}

    def add(name: str, schema: dict[str, t.Any], where: str, is_required: bool) -> None:
        if name in properties:
            raise ValueError(f"{url_name}: argument {name!r} is in both {location[name]} and {where}")
        properties[name] = schema
        location[name] = where
        if is_required:
            required.append(name)

    for param in op.get("parameters", []):
        if param["in"] not in {"path", "query"}:
            continue
        schema = dict(param.get("schema", {}))
        if param.get("description") and "description" not in schema:
            schema["description"] = param["description"]
        add(param["name"], schema, param["in"], bool(param.get("required")))

    body = op.get("requestBody")
    has_body = body is not None
    if body is not None:
        raw = body.get("content", {}).get("application/json", {}).get("schema", {})
        body_schema = _deref(raw)
        body_required = set(body_schema.get("required", []))
        for name, schema in body_schema.get("properties", {}).items():
            add(name, schema, "body", name in body_required and bool(body.get("required", True)))
    return _Spec(op, properties, tuple(required), location, has_body)


def input_schema(tool: Tool) -> dict[str, t.Any]:
    """The JSON Schema of the tool's arguments, generated from the route's OpenAPI operation."""
    spec = _spec(tool.url_name, tool.method)
    removed = set(tool.fixed) | tool.hidden
    properties = {k: copy.deepcopy(v) for k, v in spec.properties.items() if k not in removed}
    if tool.confirm is not None:
        properties["confirm"] = {
            "type": "boolean",
            "default": False,
            "description": "Set true only after the user has agreed to what the preview says.",
        }
    schema: dict[str, t.Any] = {
        "type": "object",
        "properties": properties,
        "required": [r for r in spec.required if r not in removed],
        "additionalProperties": False,
    }
    if not schema["required"]:
        del schema["required"]
    return _with_defs(schema)


def output_schema(tool: Tool) -> dict[str, t.Any]:
    """The 200/201 response schema of the tool's route with every ``$ref`` resolved (for tests; not published).

    A reference cycle is cut with an empty schema.
    """
    responses = _spec(tool.url_name, tool.method).operation.get("responses", {})
    for code in (200, 201):  # ninja keys the responses by int
        raw = responses.get(code, {}).get("content", {}).get("application/json", {}).get("schema")
        if raw is not None:
            return t.cast(dict[str, t.Any], _inline(raw, ()))
    return {}


def _inline(node: t.Any, seen: tuple[str, ...]) -> t.Any:
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str) and ref.startswith(_REF_PREFIX):
            name = ref[len(_REF_PREFIX) :]
            return {} if name in seen else _inline(_components()[name], (*seen, name))
        return {k: _inline(v, seen) for k, v in node.items()}
    if isinstance(node, list):
        return [_inline(v, seen) for v in node]
    return node


# --------------------------------------------------------------------------------------------------------------
# Calling a tool
# --------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class CallOutcome:
    """What ``execute`` produced: the result plus what the logger needs (never the arguments)."""

    result: dict[str, t.Any]
    is_error: bool
    status: int | None
    preview: bool


def drop_keys(data: t.Any, keys: frozenset[str]) -> t.Any:
    """Remove every key in ``keys`` at any depth."""
    if not keys:
        return data
    if isinstance(data, dict):
        return {k: drop_keys(v, keys) for k, v in data.items() if k not in keys}
    if isinstance(data, list):
        return [drop_keys(v, keys) for v in data]
    return data


def _error(status: int, detail: t.Any) -> CallOutcome:
    return CallOutcome({"status": status, "detail": detail}, True, status, False)


def _wrap(data: t.Any) -> dict[str, t.Any]:
    if isinstance(data, dict):
        return data
    return {"ok": True} if data is None else {"items": data}


def execute(request: HttpRequest, tool: Tool, arguments: dict[str, t.Any]) -> CallOutcome:
    """Run ``tool`` for the (already authenticated) ``/mcp`` request."""
    spec = _spec(tool.url_name, tool.method)
    args = dict(arguments)
    confirmed = args.pop("confirm", None) is True if tool.confirm is not None else False
    if tool.confirm is None and "confirm" in args:
        return _error(422, "Unknown argument(s): confirm")

    refused = sorted(k for k in args if k in tool.hidden or k in tool.fixed)
    if refused:
        return _error(422, f"Argument(s) not allowed on this tool: {', '.join(refused)}")
    unknown = sorted(k for k in args if k not in spec.properties)
    if unknown:
        return _error(422, f"Unknown argument(s): {', '.join(unknown)}")

    notice = tool.confirm(args) if tool.confirm is not None else None
    if notice is not None and not confirmed:
        return _preview(request, tool, args, notice)

    merged = {**args, **tool.fixed}
    path_kwargs = {k: str(v) for k, v in merged.items() if spec.location[k] == "path"}
    query = {k: v for k, v in merged.items() if spec.location[k] == "query" and v is not None}
    body = {k: v for k, v in merged.items() if spec.location[k] == "body"} if spec.has_body else None
    try:
        result = dispatch(
            request,
            url_name=tool.url_name,
            method=tool.method,
            path_kwargs=path_kwargs,
            query=query,
            body=body,
            anonymous=tool.anonymous,
            write=tool.write,
        )
    except NoReverseMatch:
        return _error(422, "A path argument has an invalid value.")
    if not 200 <= result.status < 300:
        return CallOutcome({"status": result.status, "detail": _detail(result)}, True, result.status, False)
    out = _wrap(drop_keys(result.data, tool.drop))
    out = budget.fit(out)
    if notice is not None:
        out = {**out, "did": notice}
    return CallOutcome(out, False, result.status, False)


def _detail(result: DispatchResult) -> t.Any:
    data = result.data
    if isinstance(data, dict) and "detail" in data:
        return data["detail"]
    return data


def _preview(request: HttpRequest, tool: Tool, args: dict[str, t.Any], notice: str) -> CallOutcome:
    out: dict[str, t.Any] = {
        "preview": True,
        "will_happen": notice,
        "tool": tool.name,
        "arguments": args,
        "next": "Show this to the user. Call again with confirm=true only after the user agrees.",
    }
    status: int | None = None
    if tool.preview is not None:
        url_name, names = tool.preview
        try:
            read = dispatch(
                request,
                url_name=url_name,
                method="GET",
                path_kwargs={n: str(args[n]) for n in names if n in args},
                query={},
                body=None,
                anonymous=False,
            )
        except NoReverseMatch:
            return _error(422, "A path argument has an invalid value.")
        status = read.status
        if 200 <= read.status < 300:
            out["details"] = budget.fit(_wrap(drop_keys(read.data, tool.drop)))
    return CallOutcome(out, False, status, True)


def call(request: HttpRequest, tool: Tool, arguments: dict[str, t.Any]) -> tuple[dict[str, t.Any], bool]:
    """``(result, is_error)`` for ``tools/call``."""
    outcome = execute(request, tool, arguments)
    return outcome.result, outcome.is_error


def tool_result(result: dict[str, t.Any], is_error: bool) -> dict[str, t.Any]:
    """The MCP ``tools/call`` result object."""
    payload: dict[str, t.Any] = {
        "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}],
        "structuredContent": result,
    }
    if is_error:
        payload["isError"] = True
    return payload


# --------------------------------------------------------------------------------------------------------------
# The table
# --------------------------------------------------------------------------------------------------------------

PUBLISH_NOTICE = (
    "Publishes the event: it becomes visible and purchasable, and staff, members (public events), invitees, "
    "ticket holders and followers are notified."
)

TOOLS: tuple[Tool, ...] = (
    Tool(
        name="list_my_organizations",
        title="List my organizations",
        description="List the organizations you own, staff or belong to. Filter and search are optional.",
        url_name="dashboard_organizations",
        method="GET",
        drop=frozenset({"contact_email"}),
    ),
    Tool(
        name="search_public_events",
        title="Search public events",
        description="Search the public events anyone can see. No sign-in data is used.",
        url_name="list_events",
        method="GET",
        anonymous=True,
        drop=frozenset({"contact_email"}),
    ),
    Tool(
        name="publish_event",
        title="Publish event",
        description=(
            "Open a draft event: it becomes visible and tickets go on sale. Needs confirm=true after the user "
            "agrees to the preview."
        ),
        url_name="update_event_status",
        method="POST",
        path_params=("event_id",),
        write=True,
        idempotent=True,
        fixed={"status": "open"},
        drop=frozenset({"contact_email"}),
        confirm=lambda args: PUBLISH_NOTICE,
    ),
)

BY_NAME: dict[str, Tool] = {tool.name: tool for tool in TOOLS}
assert len(BY_NAME) == len(TOOLS), "duplicate tool name"  # noqa: S101


def visible_tools() -> list[Tool]:
    """The tools the server offers now: write tools vanish while ``MCP_WRITE_TOOLS`` is off."""
    return [tool for tool in TOOLS if not tool.write or settings.MCP_WRITE_TOOLS]


def find_tool(name: str) -> Tool | None:
    """The visible tool called ``name``, else ``None``."""
    tool = BY_NAME.get(name)
    if tool is None or (tool.write and not settings.MCP_WRITE_TOOLS):
        return None
    return tool
