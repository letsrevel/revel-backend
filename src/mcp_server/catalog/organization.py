"""Organization settings, tags, venue (with sectors, seats, price categories) and resource tools.

All of these need the ``org:settings`` scope. The contact email is session-only and is never a tool.
"""

import typing as t

from mcp_server.catalog.base import ORG, Confirm, read, when_any, when_true, write
from mcp_server.tool import Tool

#: Visibilities that keep a new resource inside the organization's own people. Any other value (public, unlisted,
#: private, attendees-only) can reach non-members: private shows to invitees of a linked event. A value the route
#: would reject also needs the confirmation (fails closed).
_INSIDE_VISIBILITIES = frozenset({"members-only", "staff-only"})
RESOURCE_CREATE_NOTICE = (
    "Creates a resource that people outside the organization's members can see "
    "(public, unlisted, private or attendees-only)."
)

SEAT_NOTICE = "Puts seats on sale: an active seat of a venue can be bought at once on every seated event that uses it."


def _seat_flags(args: dict[str, t.Any]) -> list[t.Any]:
    """The ``is_active`` value of each seat in the call; a seat without the key counts as ``_MISSING``."""
    seats = args.get("seats")
    if not isinstance(seats, list):
        return [_MISSING]
    return [seat.get("is_active", _MISSING) if isinstance(seat, dict) else _MISSING for seat in seats]


_MISSING = object()


def _activates_seats(args: dict[str, t.Any]) -> str | None:
    """Confirm when any seat is sent with ``is_active`` other than an explicit false (fails closed)."""
    return SEAT_NOTICE if any(f is not _MISSING and f is not False for f in _seat_flags(args)) else None


def _creates_active_seats(args: dict[str, t.Any]) -> str | None:
    """Confirm unless every new seat is explicitly inactive (a new seat is active by default)."""
    return SEAT_NOTICE if any(f is not False for f in _seat_flags(args)) else None


def _create_resource_confirm(args: dict[str, t.Any]) -> str | None:
    """Confirm unless the visibility is omitted (members-only by default) or stays inside the organization."""
    visibility = args.get("visibility")
    return None if visibility is None or visibility in _INSIDE_VISIBILITIES else RESOURCE_CREATE_NOTICE


VENUE = "`venue_id` is the venue id from list_venues."
SECTOR = "`sector_id` is the sector id from list_venue_sectors."

VISIBLE_NOTICE = (
    "Makes the organization visible to everyone: its profile and public events can be found without signing in."
)
CONTACT_NOTICE = "Publishes the organization's verified contact email on its public profile."
RESOURCE_NOTICE = (
    "Changes who can see this resource or whether it shows on the organization page: a member-only resource "
    "can become visible to more people."
)


def _makes_org_public(args: dict[str, t.Any]) -> str | None:
    """Confirm when the call makes the organization or its contact mailbox public.

    Each cause adds its own notice: ``visibility`` to a public value (or a value that cannot be judged) adds
    ``VISIBLE_NOTICE``, and ``contact_method=email`` publishes the contact email, so it adds ``CONTACT_NOTICE``.
    """
    from events.models import Organization

    public = {str(v.value) for v in Organization.Visibility.publicly_accessible()}
    visibility = args.get("visibility")
    notices: list[str] = []
    # Fail closed: a value that is not a string cannot be judged, so it goes through the preview and the route
    # answers 422 on confirm.
    if ("visibility" in args and not isinstance(visibility, str)) or visibility in public:
        notices.append(VISIBLE_NOTICE)
    if args.get("contact_method") == Organization.ContactMethod.EMAIL.value:
        notices.append(CONTACT_NOTICE)
    return " ".join(notices) or None


_ORG_CONFIRM: Confirm = _makes_org_public

ORGANIZATION_TOOLS: tuple[Tool, ...] = (
    write(
        "update_organization",
        "Update organization settings",
        f"Change the public profile of an organization (description, visibility, city, social links). {ORG} "
        "Needs the org:settings scope. Making it public needs confirm=true.",
        "update_organization_profile",
        "PATCH",
        confirm=_ORG_CONFIRM,
    ),
    write(
        "update_organization_branding",
        "Update organization branding",
        f"Change the brand colors of an organization. {ORG} Send both colors: omitted colors are cleared. "
        "Check them first with preview_brand_theme.",
        "update_organization_branding",
        "PUT",
    ),
    write(
        "update_organization_faq",
        "Update the organization FAQ",
        f"Replace the whole FAQ list of an organization, in order. {ORG} "
        "Each entry is a public plain-text `question` (1-200 characters) and a markdown `answer` (up to 2000), "
        "at most 50 entries; an empty list clears it. "
        "Pass the `version` from your previous FAQ update to refuse the update if the organization changed meanwhile.",
        "update_organization_faq",
        "PUT",
    ),
    read(
        "preview_brand_theme",
        "Preview a brand theme",
        f"Show the brand theme that two colors would give, without saving it. {ORG}",
        "brand_theme_preview",
    ),
    write(
        "add_organization_tags",
        "Add organization tags",
        f"Add tags to an organization. {ORG}",
        "add_organization_tags",
        "POST",
        idempotent=True,
    ),
    write(
        "remove_organization_tags",
        "Remove organization tags",
        f"Remove tags from an organization. {ORG}",
        "remove_organization_tags",
        "POST",
        destructive=True,
        idempotent=True,
    ),
    read(
        "list_venues",
        "List venues",
        f"List the venues of an organization. {ORG}",
        "list_organization_venues",
    ),
    read("get_venue", "Get a venue", f"Detail of one venue. {ORG} {VENUE}", "get_organization_venue"),
    write(
        "create_venue",
        "Create a venue",
        f"Create a venue. {ORG} Then add price categories and sectors.",
        "create_organization_venue",
        "POST",
    ),
    write(
        "update_venue",
        "Update a venue",
        f"Change a venue. {ORG} {VENUE}",
        "update_organization_venue",
        "PUT",
    ),
    read(
        "list_venue_sectors",
        "List venue sectors",
        f"List the sectors of a venue, with their seats. {ORG} {VENUE}",
        "list_venue_sectors",
    ),
    read(
        "get_venue_sector",
        "Get a venue sector",
        f"Detail of one sector, with its seats. {ORG} {VENUE} {SECTOR}",
        "get_venue_sector",
    ),
    write(
        "create_venue_sector",
        "Create a venue sector",
        f"Add a sector (a seating area) to a venue. {ORG} {VENUE}",
        "create_venue_sector",
        "POST",
    ),
    write(
        "update_venue_sector",
        "Update a venue sector",
        f"Change a sector. {ORG} {VENUE} {SECTOR}",
        "update_venue_sector",
        "PUT",
    ),
    read(
        "list_venue_price_categories",
        "List venue price categories",
        f"List the seat price categories of a venue. {ORG} {VENUE}",
        "list_venue_price_categories",
    ),
    write(
        "create_venue_price_category",
        "Create a price category",
        f"Add a seat price category (name and color) to a venue. {ORG} {VENUE}",
        "create_venue_price_category",
        "POST",
    ),
    write(
        "update_venue_price_category",
        "Update a price category",
        f"Change a price category. {ORG} {VENUE} `category_id` is the id from list_venue_price_categories.",
        "update_venue_price_category",
        "PUT",
    ),
    write(
        "create_venue_seats",
        "Create seats in bulk",
        f"Add many seats to a sector. New seats are on sale unless is_active=false: that needs confirm=true. "
        f"{ORG} {VENUE} {SECTOR}",
        "bulk_create_venue_seats",
        "POST",
        confirm=_creates_active_seats,
    ),
    write(
        "update_venue_seats",
        "Update seats in bulk",
        f"Change many seats of a sector. Sending is_active needs confirm=true. {ORG} {VENUE} {SECTOR}",
        "bulk_update_venue_seats",
        "PUT",
        confirm=_activates_seats,
    ),
    write(
        "update_venue_seat",
        "Update one seat",
        f"Change one seat by its label. Sending is_active needs confirm=true. {ORG} {VENUE} {SECTOR}",
        "update_venue_seat",
        "PUT",
        confirm=when_true(SEAT_NOTICE, "is_active"),
    ),
    write(
        "paint_venue_seats",
        "Set the price category of seats",
        f"Give seats a price category. Set `preview` to see the effect first. {ORG} {VENUE}",
        "paint_venue_seats",
        "PUT",
    ),
    read(
        "list_organization_resources",
        "List organization resources",
        f"List the resources (links and texts) of an organization. {ORG}",
        "list_organization_resources_admin",
    ),
    read(
        "get_organization_resource",
        "Get an organization resource",
        f"Detail of one resource. {ORG} `resource_id` is the id from list_organization_resources.",
        "get_organization_resource",
    ),
    write(
        "create_organization_resource",
        "Create an organization resource",
        "Create a link or text resource (no file uploads). Set `resource_type` to `link` and send `link`, or to "
        "`text` and send `text`. To show it on events or series, send their ids in `event_ids` and "
        f"`event_series_ids` (from list_my_events and list_my_event_series). {ORG}",
        "create_organization_resource",
        "POST",
        confirm=_create_resource_confirm,
        form=True,
        restrict={"resource_type": ("link", "text")},
    ),
    write(
        "update_organization_resource",
        "Update an organization resource",
        f"Change a link or text resource. {ORG} `resource_id` is the id from list_organization_resources.",
        "update_organization_resource",
        "PUT",
        confirm=when_any(RESOURCE_NOTICE, "visibility", "display_on_organization_page"),
    ),
)
