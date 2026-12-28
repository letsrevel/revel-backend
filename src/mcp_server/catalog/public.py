"""Public read tools: events, series, organizations and reference data, as an anonymous visitor sees them."""

from mcp_server.catalog.base import read
from mcp_server.tool import Tool

PUBLIC_TOOLS: tuple[Tool, ...] = (
    read(
        "explain_access_rules",
        "Explain the access rules",
        "Revel's rules on who can see an event, RSVP or get a ticket, in plain words. Pass `topic` to read the "
        "rules of one topic. Without it, the tool lists the topics. The rules are general: they do not say whether "
        "a certain person can attend.",
        "access_rules",
        anonymous=True,
    ),
    read(
        "get_public_event_by_slugs",
        "Get a public event by slugs",
        "Public detail of one event by `org_slug` and `event_slug`.",
        "get_event_by_slug",
        anonymous=True,
    ),
    read(
        "list_public_calendar",
        "List the public calendar",
        "Public events in a calendar view. Pass `year`, `month` or `week` to choose the period. "
        "`search` filters by text.",
        "calendar_events",
        anonymous=True,
    ),
    read(
        "list_public_ticket_tiers",
        "List public ticket tiers",
        "Ticket tiers of a public event, as a visitor sees them. `event_id` is from search_public_events.",
        "tier_list",
        anonymous=True,
    ),
    read(
        "get_tier_seat_availability",
        "Get tier seat availability",
        "Seats still available for one tier of a seated event. `event_id` is from search_public_events. "
        "`tier_id` is from list_public_ticket_tiers.",
        "tier_seat_availability",
        anonymous=True,
    ),
    read(
        "get_seating_chart",
        "Get the seating chart",
        "Venue seating chart of a seated event. `event_id` is from search_public_events.",
        "event_seating_chart",
        anonymous=True,
    ),
    read(
        "get_seating_availability",
        "Get seating availability",
        "Which seats of a seated event are free. `event_id` is from search_public_events.",
        "event_seating_availability",
        anonymous=True,
        drop=frozenset({"my_holds", "my_holds_expire_at"}),
    ),
    read(
        "list_event_resources",
        "List public event resources",
        "Public links and texts of an event. `event_id` is from search_public_events.",
        "list_event_resources",
        anonymous=True,
    ),
    read(
        "list_public_event_series",
        "List public event series",
        "List the public event series. Filter and search are optional.",
        "list_event_series",
        anonymous=True,
    ),
    read(
        "get_public_event_series",
        "Get a public event series",
        "Public detail of one event series. `series_id` is from list_public_event_series.",
        "get_event_series",
        anonymous=True,
    ),
    read(
        "get_public_event_series_by_slugs",
        "Get a public event series by slugs",
        "Public detail of one event series by `org_slug` and `series_slug`.",
        "get_event_series_by_slugs",
        anonymous=True,
    ),
    read(
        "list_event_series_resources",
        "List public series resources",
        "Public links and texts of an event series. `series_id` is from list_public_event_series.",
        "list_event_series_resources",
        anonymous=True,
    ),
    read(
        "list_public_series_passes",
        "List public series passes",
        "Passes on sale for an event series. `series_id` is from list_public_event_series.",
        "list_series_passes",
        anonymous=True,
    ),
    read(
        "get_public_organization",
        "Get a public organization",
        "Public detail of one organization. `slug` is the organization slug.",
        "get_organization",
        anonymous=True,
    ),
    read(
        "list_public_membership_tiers",
        "List public membership tiers",
        "Membership tiers of an organization, as a visitor sees them. `slug` is the organization slug.",
        "list_organization_membership_tiers",
        anonymous=True,
    ),
    read(
        "list_public_membership_plans",
        "List public membership plans",
        "Membership plans of an organization, as a visitor sees them. `slug` is the organization slug.",
        "list_organization_membership_plans",
        anonymous=True,
    ),
    read(
        "list_public_organization_resources",
        "List public organization resources",
        "Public links and texts of an organization. `slug` is the organization slug.",
        "list_organization_resources",
        anonymous=True,
    ),
    read(
        "list_cities",
        "List cities",
        "Search cities. Read `id` for `city_id` in the event tools.",
        "list_cities",
        anonymous=True,
    ),
    read(
        "get_city",
        "Get a city",
        "Detail of one city. `city_id` is from list_cities.",
        "get_city",
        anonymous=True,
    ),
    read(
        "list_countries",
        "List countries",
        "List the countries that have cities.",
        "list_countries",
        anonymous=True,
    ),
)
