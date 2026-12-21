"""Potluck tools. The list has no person fields; an edit is silent.

The attendee tools (``me:potluck``, #1911) act for the connected user only: no tool takes an assignee, so nobody can
claim for another person.
"""

from mcp_server.catalog.base import EVENT, always, read, write
from mcp_server.tool import Tool

#: ``note`` is free text that any attendee can write on an item, so it stays out of results (hard rule 1).
#: ``name`` and ``quantity`` stay: they are event content (what to bring), and no author or assignee is returned
#: (owner decision via lead, 2026-12-09).
DROP_NOTE = frozenset({"note"})
ITEM = "`item_id` is the potluck item id from list_potluck_items."
ATTENDEE_ITEM = "`item_id` is the potluck item id from list_attendee_potluck_items."
#: An attendee tool works for an event the user attends; ``list_my_events`` lists those too.
ATTENDEE_EVENT = (
    "`event_id` is from list_my_events. Needs your attending ticket or YES RSVP, or that you organize the event."
)

POTLUCK_TOOLS: tuple[Tool, ...] = (
    read(
        "list_potluck_items",
        "List potluck items",
        f"List the potluck items of an event. It says if an item is taken, never by whom. {EVENT}",
        "list_potluck_items",
        drop=DROP_NOTE,
    ),
    write(
        "create_potluck_item",
        "Add a potluck item",
        f"Add an item to the potluck list of an event as an organizer. The item starts unclaimed. To add an item and "
        f"claim it for yourself, use add_and_claim_potluck_item. {EVENT}",
        "create_potluck_item_as_organizer",
        "POST",
        drop=DROP_NOTE,
        confirm=always(
            "Adds a potluck item. If the potluck is open, eligible people at the event get a notification, unless they "
            "turned it off."
        ),
    ),
    write(
        "update_potluck_item",
        "Update a potluck item",
        f"Change the name, type, quantity or note of a potluck item. {EVENT} {ITEM}",
        "update_potluck_item",
        "PUT",
        hidden=frozenset({"claim"}),
        drop=DROP_NOTE,
    ),
    read(
        "list_attendee_potluck_items",
        "List potluck items (attendee)",
        "List the potluck items of an event you can see. It says if an item is taken and if you hold it, never who "
        "else holds it. `event_id` is from list_my_events.",
        "list_potluck_items_as_attendee",
        drop=DROP_NOTE,
    ),
    write(
        "add_and_claim_potluck_item",
        "Add a potluck item and claim it",
        f"Add an item to the potluck list of an event and claim it for yourself, the connected user. "
        f"The potluck must be open. {ATTENDEE_EVENT}",
        "create_potluck_item_as_attendee",
        "POST",
        fixed={"claim": True},
        drop=DROP_NOTE,
        confirm=always(
            "Adds a potluck item that you will bring. Eligible people at the event get a notification, unless they "
            "turned it off."
        ),
    ),
    write(
        "claim_potluck_item",
        "Claim a potluck item",
        f"Claim a potluck item for yourself, the connected user, so you bring it. It fails if someone else holds "
        f"it. As in the app, you can claim while the potluck is closed. {ATTENDEE_EVENT} {ATTENDEE_ITEM}",
        "claim_potluck_item_as_attendee",
        "POST",
        drop=DROP_NOTE,
        confirm=always(
            "Claims the item for you. Eligible people at the event get a notification, unless they turned it off."
        ),
    ),
    write(
        "unclaim_potluck_item",
        "Release a potluck item",
        f"Release a potluck item that you hold, so someone else can bring it. {ATTENDEE_EVENT} {ATTENDEE_ITEM}",
        "unclaim_potluck_item_as_attendee",
        "POST",
        drop=DROP_NOTE,
        confirm=always(
            "Releases the item. Eligible people at the event get a notification, unless they turned it off."
        ),
    ),
)
