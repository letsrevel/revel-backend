"""The MCP tool catalog, one module per area. ``tools`` assembles ``CATALOG`` into ``TOOLS``."""

from mcp_server.catalog.announcements import ANNOUNCEMENT_TOOLS
from mcp_server.catalog.deletes import DELETE_TOOLS
from mcp_server.catalog.events import EVENT_TOOLS
from mcp_server.catalog.finance import FINANCE_TOOLS
from mcp_server.catalog.membership import MEMBERSHIP_TOOLS
from mcp_server.catalog.organization import ORGANIZATION_TOOLS
from mcp_server.catalog.public import PUBLIC_TOOLS
from mcp_server.catalog.potluck import POTLUCK_TOOLS
from mcp_server.catalog.questionnaires import QUESTIONNAIRE_TOOLS
from mcp_server.catalog.reads import READ_TOOLS
from mcp_server.catalog.series import SERIES_TOOLS
from mcp_server.catalog.tickets import TICKET_TOOLS
from mcp_server.tool import Tool

#: Tools by area, for the tests and the report.
AREAS: dict[str, tuple[Tool, ...]] = {
    "reads": READ_TOOLS,
    "events": EVENT_TOOLS,
    "series": SERIES_TOOLS,
    "tickets": TICKET_TOOLS,
    "questionnaires": QUESTIONNAIRE_TOOLS,
    "organization": ORGANIZATION_TOOLS,
    "membership": MEMBERSHIP_TOOLS,
    "announcements": ANNOUNCEMENT_TOOLS,
    "potluck": POTLUCK_TOOLS,
    "deletes": DELETE_TOOLS,
    "public": PUBLIC_TOOLS,
    "finance": FINANCE_TOOLS,
}

CATALOG: tuple[Tool, ...] = tuple(tool for tools in AREAS.values() for tool in tools)
