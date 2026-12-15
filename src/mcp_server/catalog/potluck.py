"""Potluck tools. The list has no person fields; an edit is silent."""

from mcp_server.catalog.base import EVENT, always, read, write
from mcp_server.tool import Tool

#: ``note`` is free text that any attendee can write on an item, so it stays out of results (hard rule 1).
#: ``name`` and ``quantity`` stay: they are event content (what to bring), and no author or assignee is returned
#: (owner decision via lead, 2026-12-09).
DROP_NOTE = frozenset({"note"})
ITEM = "`item_id` is the potluck item id from list_potluck_items."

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
        f"Add an item to the potluck list of an event. The item starts unclaimed: you cannot claim it. {EVENT}",
        "create_potluck_item_as_organizer",
        "POST",
        drop=DROP_NOTE,
        confirm=always(
            "Adds a potluck item. Eligible people at the event get a notification, unless they turned it off."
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
)
