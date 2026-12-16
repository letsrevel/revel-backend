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
from contextlib import nullcontext
from dataclasses import dataclass

from django.conf import settings
from django.http import HttpRequest
from django.urls import NoReverseMatch

from events.suppression import suppress_default_tier_creation
from mcp_server import budget
from mcp_server.catalog import CATALOG
from mcp_server.catalog.base import DROP_PREFIXES, KEEP_KEYS
from mcp_server.dispatch import DispatchResult, dispatch, operation_id
from mcp_server.tool import Tool

INSTRUCTIONS = (
    "Revel is an event and ticketing platform. These tools let an organizer manage their organizations and "
    "events, and let anyone search public events.\n"
    "Organizer setup order: create_event makes a DRAFT event. Then add ticket tiers, then questionnaire "
    "definitions. Call publish_event last: it makes the event visible and purchasable.\n"
    "Confirm protocol: a tool that notifies people, goes public or opens sales does nothing at first. It returns "
    "a preview that says what will happen. Show this to the user. Call the same tool again with confirm=true "
    "only after the user agrees.\n"
    "By design, no tool returns or acts on data about people (attendees, tickets, RSVPs, invitations, members, staff, "
    "check-ins, questionnaire answers). Counts and group announcements are fine. This protects privacy and follows the "
    "Revel privacy policy. If the user asks "
    "for such a task, say so and tell them to do it in Revel itself.\n"
    "Lists are paginated: pass page and page_size to get other pages."
)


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
    out: dict[str, t.Any] = _walk_refs(schema, found)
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


#: OpenAPI header parameter -> tool argument. Other header parameters are not tool arguments.
_HEADER_ARGS = {"If-Match": "version"}
_VERSION_SCHEMA: dict[str, t.Any] = {
    "type": "string",
    "description": ("The `version` from your last read. Refused (412) if it changed since. Omit to skip the check."),
}


@dataclass(frozen=True)
class _Spec:
    """The generated shape of a tool's inputs."""

    operation: dict[str, t.Any]
    properties: dict[str, dict[str, t.Any]]
    required: tuple[str, ...]
    #: argument name -> "path" | "query" | "body" | "header"
    location: dict[str, str]
    has_body: bool


def _param_argument(param: dict[str, t.Any]) -> tuple[str, dict[str, t.Any]] | None:
    """The tool argument (name, schema) of an OpenAPI parameter, or ``None`` if it is not a tool argument."""
    if param["in"] == "header":
        if param["name"] not in _HEADER_ARGS:
            return None
        return _HEADER_ARGS[param["name"]], dict(_VERSION_SCHEMA)
    if param["in"] not in {"path", "query"}:
        return None
    schema = dict(param.get("schema", {}))
    if param.get("description") and "description" not in schema:
        schema["description"] = param["description"]
    return param["name"], schema


#: Request body content types a tool can read its arguments from, in order of preference.
_BODY_CONTENT_TYPES = ("application/json", "multipart/form-data", "application/x-www-form-urlencoded")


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
        arg = _param_argument(param)
        if arg is not None:
            add(arg[0], arg[1], param["in"], bool(param.get("required")))

    body = op.get("requestBody")
    has_body = body is not None
    if body is not None:
        content = body.get("content", {})
        raw: dict[str, t.Any] = next((content[ct]["schema"] for ct in _BODY_CONTENT_TYPES if ct in content), {})
        body_schema = _deref(raw)
        body_required = set(body_schema.get("required", []))
        for name, schema in body_schema.get("properties", {}).items():
            add(name, schema, "body", name in body_required and bool(body.get("required", True)))
    return _Spec(op, properties, tuple(required), location, has_body)


#: Keys whose value is a mapping of NAMES (not schema keywords): a ``title`` here is a name, kept as is.
_NAME_MAPS = frozenset({"properties", "$defs"})


def _strip_titles(node: t.Any, in_names: bool = False) -> t.Any:
    """Remove the ``title`` keywords (pydantic adds one to every property) but keep properties named ``title``."""
    if isinstance(node, dict):
        return {
            k: _strip_titles(v, k in _NAME_MAPS and not in_names)
            for k, v in node.items()
            if in_names or not (k == "title" and isinstance(v, str))
        }
    if isinstance(node, list):
        return [_strip_titles(v) for v in node]
    return node


#: tool name -> (the tool, its input schema). The tool is kept so a different ``Tool`` with the same name (in a
#: test) never gets another tool's schema.
_LISTING_SCHEMAS: dict[str, tuple[Tool, dict[str, t.Any]]] = {}


def input_schema(tool: Tool) -> dict[str, t.Any]:
    """The JSON Schema of the tool's arguments (built once per tool; callers must not mutate it)."""
    cached = _LISTING_SCHEMAS.get(tool.name)
    if cached is not None and cached[0] is tool:
        return cached[1]
    schema = _build_input_schema(tool)
    _LISTING_SCHEMAS[tool.name] = (tool, schema)
    return schema


def warm_if_enabled() -> None:
    """Warm the schemas at web start-up (``wsgi``/``asgi``), only while the MCP endpoint is on."""
    if settings.MCP_ENABLED:
        warm()


def warm() -> None:
    """Build the input schema of every tool, so the first ``tools/list`` is fast. Needs no database."""
    for tool in TOOLS:
        input_schema(tool)


def _build_input_schema(tool: Tool) -> dict[str, t.Any]:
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
    for arg, allowed in tool.restrict.items():
        if arg in properties:
            properties[arg] = {
                "type": "string",
                "enum": list(allowed),
                **{k: v for k, v in properties[arg].items() if k == "description"},
            }
    required = [r for r in spec.required if r not in removed]
    if tool.require_body:
        required += [k for k in properties if spec.location.get(k) == "body" and k not in required]
    schema: dict[str, t.Any] = {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }
    if not schema["required"]:
        del schema["required"]
    return t.cast(dict[str, t.Any], _strip_titles(_with_defs(schema)))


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


def drop_keys(data: t.Any, keys: frozenset[str], keep: frozenset[str] = frozenset()) -> t.Any:
    """Remove every key in ``keys``, and every key starting with a ``DROP_PREFIXES`` entry, at any depth.

    A ``KEEP_KEYS`` or ``keep`` (per-tool) entry survives the prefix rule (not an explicit entry in ``keys``).
    """
    if isinstance(data, dict):
        kept = KEEP_KEYS | keep
        return {
            k: drop_keys(v, keys, keep)
            for k, v in data.items()
            if k not in keys and (k in kept or not k.startswith(DROP_PREFIXES))
        }
    if isinstance(data, list):
        return [drop_keys(v, keys, keep) for v in data]
    return data


def _error(status: int, detail: t.Any) -> CallOutcome:
    return CallOutcome({"status": status, "detail": detail}, True, status, False)


def _wrap(data: t.Any) -> dict[str, t.Any]:
    if isinstance(data, dict):
        return data
    return {"ok": True} if data is None else {"items": data}


def _notice(tool: Tool, args: dict[str, t.Any]) -> str | None:
    """The confirm notice for these arguments. A gate that cannot judge them fails closed (preview)."""
    if tool.confirm is None:
        return None
    try:
        return tool.confirm(args)
    except TypeError, ValueError:
        return "The arguments could not be checked, so the call needs your confirmation first."


def execute(request: HttpRequest, tool: Tool, arguments: dict[str, t.Any]) -> CallOutcome:
    """Run ``tool`` for the (already authenticated) ``/mcp`` request."""
    spec = _spec(tool.url_name, tool.method)
    args = dict(arguments)
    confirmed = args.pop("confirm", None) is True if tool.confirm is not None else False
    if tool.confirm is None and "confirm" in args:
        return _error(422, "Unknown argument(s): confirm")

    removed = set(tool.fixed) | tool.hidden
    refused = sorted(k for k in args if k in tool.hidden or k in tool.fixed)
    if refused:
        return _error(422, f"Argument(s) not allowed on this tool: {', '.join(refused)}")
    unknown = sorted(k for k in args if k not in spec.properties)
    if unknown:
        return _error(422, f"Unknown argument(s): {', '.join(unknown)}")

    if tool.require_body:
        missing = [k for k, where in spec.location.items() if where == "body" and k not in args and k not in removed]
        if missing:
            return _error(
                422,
                f"Missing argument(s): {', '.join(missing)}. This tool replaces every field: send the current "
                "value of each field you keep (read get_questionnaire first).",
            )

    notice = _notice(tool, args)
    if notice is not None and not confirmed:
        return _preview(request, tool, args, notice)

    merged = {**args, **tool.fixed}
    path_kwargs = {k: str(v) for k, v in merged.items() if spec.location[k] == "path"}
    query = {k: v for k, v in merged.items() if spec.location[k] == "query" and v is not None}
    body = {k: v for k, v in merged.items() if spec.location[k] == "body"} if spec.has_body else None
    headers = _headers(spec, merged)
    try:
        # The assistant adds its own tiers: no MCP write creates the default "General Admission" tier (#1766).
        with suppress_default_tier_creation() if tool.write else nullcontext():
            result = dispatch(
                request,
                url_name=tool.url_name,
                method=tool.method,
                path_kwargs=path_kwargs,
                query=query,
                body=body,
                anonymous=tool.anonymous,
                write=tool.write,
                headers=headers,
                form=tool.form,
            )
    except NoReverseMatch:
        return _error(422, "A path argument has an invalid value.")
    if not 200 <= result.status < 300:
        return CallOutcome({"status": result.status, **_error_body(result)}, True, result.status, False)
    out = _with_version(_wrap(drop_keys(result.data, tool.drop, tool.keep)), result.etag)
    out = budget.fit(out)
    if notice is not None:
        out = {**out, "did": notice}
    return CallOutcome(out, False, result.status, False)


def _headers(spec: _Spec, merged: dict[str, t.Any]) -> dict[str, str]:
    """The request headers that tool arguments set (``version`` -> ``If-Match``)."""
    header_names = {arg: header for header, arg in _HEADER_ARGS.items()}
    return {header_names[k]: str(v) for k, v in merged.items() if spec.location[k] == "header" and v is not None}


def _with_version(out: dict[str, t.Any], etag: str | None) -> dict[str, t.Any]:
    """Add ``version`` (the ETag without the weak prefix and the quotes) when the route sent an ETag."""
    if not etag or "version" in out:
        return out
    return {**out, "version": etag.removeprefix("W/").strip('"')}


def _error_body(result: DispatchResult) -> dict[str, t.Any]:
    """``detail``, plus every other key of a structured refusal (a body with a ``code``), e.g. ``allowed``."""
    data = result.data
    if isinstance(data, dict) and "code" in data:
        return {"detail": _detail(result), **{k: v for k, v in data.items() if k not in ("detail", "status")}}
    return {"detail": _detail(result)}


def _detail(result: DispatchResult) -> t.Any:
    data = result.data
    if isinstance(data, dict) and "detail" in data:
        return data["detail"]
    return data


#: The announcement fields shown as the audience in a preview. Never a person field (``created_by_name`` is not
#: here, and ``COMMON_DROP`` removes it anyway).
#: Rows a preview asks of a list read (the most PageNumberPaginationExtra allows is 200).
PREVIEW_PAGE_SIZE = 100

_AUDIENCE_KEYS = (
    "title",
    "target_all_members",
    "target_staff_only",
    "event_name",
    "past_visibility",
    "resend_to_new_signups",
    "scheduled_at",
)


def _audience(data: dict[str, t.Any]) -> dict[str, t.Any]:
    """Summarize who an announcement reaches, from ``get_announcement`` (no names of people)."""
    audience = {k: data.get(k) for k in _AUDIENCE_KEYS}
    audience["target_tiers"] = [tier.get("name") for tier in data.get("target_tiers") or [] if isinstance(tier, dict)]
    return audience


def _preview(request: HttpRequest, tool: Tool, args: dict[str, t.Any], notice: str) -> CallOutcome:
    out: dict[str, t.Any] = {
        "preview": True,
        "will_happen": notice,
        "tool": tool.name,
        # Echo the caller's arguments minus the tool's dropped keys (a potluck ``note`` stays out of previews too).
        "arguments": budget.fit(drop_keys(args, tool.drop, tool.keep)),
        "next": "Show this to the user. Call again with confirm=true only after the user agrees.",
    }
    status: int | None = None
    details: dict[str, t.Any] = {}
    for url_name, names in tool.preview:
        try:
            read = dispatch(
                request,
                url_name=url_name,
                method="GET",
                path_kwargs={n: str(args[n]) for n in names if n in args},
                # A list read shows its first 100 rows (routes without pagination ignore the parameter).
                # ponytail: a list longer than that is cut; a single-row read or per-entry query is the upgrade.
                query={"page_size": PREVIEW_PAGE_SIZE},
                body=None,
                anonymous=False,
            )
        except NoReverseMatch:
            return _error(422, "A path argument has an invalid value.")
        if not 200 <= read.status < 300:
            # Fail closed: a preview without its facts (count, audience) must not lead to a confirm.
            return CallOutcome({"status": read.status, "detail": _detail(read)}, True, read.status, False)
        status = read.status
        data = _wrap(drop_keys(read.data, tool.drop, tool.keep))
        if url_name == "get_announcement":
            details["audience"] = _audience(data)
        else:
            details.update(data)
    if details:
        out["details"] = budget.fit(details)
    return CallOutcome(out, False, status, True)


def tool_result(result: dict[str, t.Any], is_error: bool) -> dict[str, t.Any]:
    """The MCP ``tools/call`` result object."""
    payload: dict[str, t.Any] = {
        "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, separators=(",", ":"))}],
        "structuredContent": result,
    }
    if is_error:
        payload["isError"] = True
    return payload


# --------------------------------------------------------------------------------------------------------------
# The table
# --------------------------------------------------------------------------------------------------------------

TOOLS: tuple[Tool, ...] = CATALOG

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
