"""The ``Tool`` dataclass: one MCP tool, mapped to one REST route.

Kept apart from ``tools`` so the catalog modules can import it without an import cycle.
"""

import typing as t
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field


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
        keep: Response keys that survive the ``DROP_PREFIXES`` rule for this tool only, at any depth.
        fixed: Arguments forced to a value; removed from the input schema.
        hidden: Input fields removed from the schema and refused if sent.
        confirm: Returns the notice to show the user when confirmation is needed, else ``None``.
        require_body: The route is a PUT whose schema defaults the fields a caller leaves out, so a partial call
            would reset them. Every body field is required (in the schema and at call time).
        form: The route takes ``Form[...]`` (multipart in OpenAPI): read its schema from the form content and send
            the arguments form-encoded.
        restrict: ``{argument: allowed values}``: the input schema offers only these values (the route still
            validates; this is not a guard).
        preview: ``((url_name, path argument names), ...)``: READ routes dispatched with the same auth to enrich
            the confirmation preview.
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
    keep: frozenset[str] = frozenset()
    fixed: Mapping[str, t.Any] = field(default_factory=dict)
    hidden: frozenset[str] = frozenset()
    confirm: Callable[[dict[str, t.Any]], str | None] | None = None
    preview: tuple[tuple[str, tuple[str, ...]], ...] = ()
    require_body: bool = False
    form: bool = False
    restrict: Mapping[str, tuple[str, ...]] = field(default_factory=dict)

    def listing(self) -> dict[str, t.Any]:
        """The ``tools/list`` entry."""
        from mcp_server import tools

        return {
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "inputSchema": tools.input_schema(self),
            "annotations": {
                "readOnlyHint": not self.write,
                "destructiveHint": self.destructive,
                "idempotentHint": self.idempotent,
                "openWorldHint": False,
            },
        }
