"""Organization settings, tags, venue (with sectors, seats, price categories) and resource tools.

All of these need the ``org:settings`` scope. The contact email is session-only and is never a tool.
"""

import typing as t

from mcp_server.catalog.base import ORG, Confirm, read, when_any, write
from mcp_server.tool import Tool

VENUE = "`venue_id` is the venue id from list_venues."
SECTOR = "`sector_id` is the sector id from list_venue_sectors."

VISIBLE_NOTICE = (
    "Makes the organization visible to everyone: its profile and public events can be found without signing in."
)
RESOURCE_NOTICE = (
    "Changes who can see this resource or whether it shows on the organization page: a member-only resource "
    "can become visible to more people."
)


def _makes_org_public(args: dict[str, t.Any]) -> str | None:
    """Confirm when the call makes the organization or its contact mailbox public.

    ``contact_method=email`` publishes the contact email in the public organization payloads.
    """
    from events.models import Organization

    public = {str(v.value) for v in Organization.Visibility.publicly_accessible()}
    if args.get("visibility") in public or args.get("contact_method") == Organization.ContactMethod.EMAIL.value:
        return VISIBLE_NOTICE
    return None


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
        f"Change the brand colors of an organization. {ORG} Check them first with preview_brand_theme.",
        "update_organization_branding",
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
    write(
        "delete_venue_sector",
        "Delete a venue sector",
        f"Delete a sector and its seats. {ORG} {VENUE} {SECTOR}",
        "delete_venue_sector",
        "DELETE",
        destructive=True,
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
        "delete_venue_price_category",
        "Delete a price category",
        f"Delete a price category. {ORG} {VENUE} `category_id` is the id from list_venue_price_categories.",
        "delete_venue_price_category",
        "DELETE",
        destructive=True,
    ),
    write(
        "create_venue_seats",
        "Create seats in bulk",
        f"Add many seats to a sector. {ORG} {VENUE} {SECTOR}",
        "bulk_create_venue_seats",
        "POST",
    ),
    write(
        "update_venue_seats",
        "Update seats in bulk",
        f"Change many seats of a sector. {ORG} {VENUE} {SECTOR}",
        "bulk_update_venue_seats",
        "PUT",
    ),
    write(
        "delete_venue_seats",
        "Delete seats in bulk",
        f"Delete seats of a sector by label. {ORG} {VENUE} {SECTOR}",
        "bulk_delete_venue_seats",
        "POST",
        destructive=True,
        idempotent=True,
    ),
    write(
        "update_venue_seat",
        "Update one seat",
        f"Change one seat by its label. {ORG} {VENUE} {SECTOR}",
        "update_venue_seat",
        "PUT",
    ),
    write(
        "delete_venue_seat",
        "Delete one seat",
        f"Delete one seat by its label. {ORG} {VENUE} {SECTOR}",
        "delete_venue_seat",
        "DELETE",
        destructive=True,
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
        "update_organization_resource",
        "Update an organization resource",
        f"Change a link or text resource. {ORG} `resource_id` is the id from list_organization_resources.",
        "update_organization_resource",
        "PUT",
        confirm=when_any(RESOURCE_NOTICE, "visibility", "display_on_organization_page"),
    ),
)
