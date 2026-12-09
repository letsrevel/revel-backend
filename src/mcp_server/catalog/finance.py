"""Finance aggregate tools: counts and sums only."""

from mcp_server.catalog.base import EVENT, ORG, read
from mcp_server.tool import Tool

FINANCE_TOOLS: tuple[Tool, ...] = (
    read(
        "get_event_revenue",
        "Get event revenue",
        f"Revenue totals of an event. {EVENT}",
        "event_revenue",
    ),
    read(
        "get_event_ticket_attribution",
        "Get event ticket attribution",
        f"Ticket sales of an event by source. Counts only. {EVENT}",
        "ticket_attribution_breakdown",
    ),
    read(
        "get_organization_ticket_attribution",
        "Get organization ticket attribution",
        f"Ticket sales of an organization by source. Counts only. {ORG}",
        "organization_ticket_attribution_breakdown",
    ),
    read(
        "get_subscription_metrics",
        "Get subscription metrics",
        f"Membership subscription counts and sums of an organization. {ORG}",
        "get_subscription_metrics",
    ),
)
