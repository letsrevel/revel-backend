"""Account-level read tools."""

from mcp_server.catalog.base import read
from mcp_server.tool import Tool

READ_TOOLS: tuple[Tool, ...] = (
    read(
        "list_my_organizations",
        "List my organizations",
        "List the organizations you own, staff or belong to. Filter and search are optional. Read `slug` and "
        "`id` for the other tools.",
        "dashboard_organizations",
    ),
    read(
        "list_my_event_series",
        "List my event series",
        "List the event series of the organizations you own or staff. Read `id` for the series tools.",
        "dashboard_event_series",
    ),
    read(
        "list_my_calendar",
        "List my calendar",
        "Your calendar: events you attend or manage in a period. Pass `year`, `month` or `week`.",
        "dashboard_calendar",
    ),
    read(
        "list_tags",
        "List tags",
        "List the public tags used for events, series and organizations.",
        "list_tags",
        anonymous=True,
    ),
)
