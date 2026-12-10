"""Potluck tools. The list has no person fields; an edit tells the event's participants."""

from mcp_server.catalog.base import EVENT, always, read, write
from mcp_server.tool import Tool

POTLUCK_NOTICE = "Changes a potluck item. Eligible people at the event get a notification about it."
#: ``note`` is free text that any attendee can write on an item, so it stays out of results (hard rule 1).
#: ``name`` and ``quantity`` stay: they are event content (what to bring), and no author or assignee is returned
#: (owner decision via lead, 2026-12-09).
DROP_NOTE = frozenset({"note"})
#: The update response is not annotated, so ``is_assigned`` and ``is_owned`` always read false there: drop them.
DROP_UPDATE = DROP_NOTE | {"is_assigned", "is_owned"}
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
        "update_potluck_item",
        "Update a potluck item",
        f"Change the name, type, quantity or note of a potluck item. {EVENT} {ITEM} Needs confirm=true.",
        "update_potluck_item",
        "PUT",
        # Every confirmed save notifies again, so a retry is not free.
        idempotent=False,
        confirm=always(POTLUCK_NOTICE),
        hidden=frozenset({"claim"}),
        drop=DROP_UPDATE,
    ),
)
