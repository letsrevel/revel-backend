"""Ticket tier, series pass, discount code and seating-override tools."""

from mcp_server.catalog.base import EVENT, ORG, SERIES, always, read, unless_true, write
from mcp_server.tool import Tool

TIER_NOTICE = (
    "Puts a ticket tier on sale: if the event is OPEN, people can buy it at once. Set sales_paused=true to "
    "keep it off sale."
)
PASS_NOTICE = "Creates or changes a series pass that people can buy at once at this price."
PRICE_RULE = "An ONLINE (Stripe) tier needs a price of 1.00 or more."
TIER = "`tier_id` is the tier id from list_ticket_tiers."
CODE = "`code_id` is the discount code id from list_discount_codes."

TICKET_TOOLS: tuple[Tool, ...] = (
    read(
        "list_ticket_tiers",
        "List ticket tiers",
        f"List the ticket tiers of an event. {EVENT}",
        "list_ticket_tiers",
    ),
    write(
        "create_ticket_tier",
        "Create a ticket tier",
        f"Add a ticket tier to an event. {EVENT} {PRICE_RULE} Needs confirm=true unless sales_paused=true.",
        "create_ticket_tier",
        "POST",
        confirm=unless_true(TIER_NOTICE, "sales_paused"),
    ),
    write(
        "update_ticket_tier",
        "Update a ticket tier",
        f"Change a ticket tier. Send only what changes. {EVENT} {TIER} {PRICE_RULE} Needs confirm=true unless "
        "sales_paused=true.",
        "update_ticket_tier",
        "PUT",
        confirm=unless_true(TIER_NOTICE, "sales_paused"),
    ),
    write(
        "reorder_ticket_tiers",
        "Reorder ticket tiers",
        f"Set the display order of the tiers of an event: pass every tier id in the new order. {EVENT}",
        "reorder_ticket_tiers",
        "PATCH",
    ),
    write(
        "block_seats",
        "Block or release seats",
        "Block seats of a seated event so nobody can buy them, or release blocked seats. Releasing seats puts "
        f"them back on sale. {EVENT}",
        "event_seating_overrides",
        "PUT",
    ),
    read(
        "list_series_passes",
        "List series passes",
        f"List the passes of an event series. {SERIES}",
        "admin_list_series_passes",
    ),
    write(
        "create_series_pass",
        "Create a series pass",
        f"Create a pass that gives entry to several events of a series. {SERIES} {PRICE_RULE} Needs confirm=true.",
        "create_series_pass",
        "POST",
        confirm=always(PASS_NOTICE),
    ),
    write(
        "update_series_pass",
        "Update a series pass",
        f"Change a series pass. {SERIES} `pass_id` is the pass id from list_series_passes. Needs confirm=true.",
        "update_series_pass",
        "PATCH",
        confirm=always(PASS_NOTICE),
    ),
    read(
        "list_discount_codes",
        "List discount codes",
        f"List the discount codes of an organization. {ORG}",
        "list_discount_codes",
    ),
    read(
        "get_discount_code",
        "Get a discount code",
        f"Detail of one discount code. {ORG} {CODE}",
        "get_discount_code",
    ),
    write(
        "create_discount_code",
        "Create a discount code",
        f"Create a discount code. {ORG} Codes are not public: only people who know the code can use it.",
        "create_discount_code",
        "POST",
    ),
    write(
        "update_discount_code",
        "Update a discount code",
        f"Change a discount code. Set is_active=false to stop its use. {ORG} {CODE}",
        "update_discount_code",
        "PATCH",
    ),
)
