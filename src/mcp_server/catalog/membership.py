"""Membership tier and subscription plan setup tools. No member, subscription or payment data."""

from mcp_server.catalog.base import ORG, always, read, write
from mcp_server.tool import Tool

TIER = "`tier_id` is the membership tier id from list_membership_tiers."
PLAN = "`plan_id` is the plan id from list_membership_plans."
PLAN_NOTICE = "Sets the price and terms of a membership plan: members and buyers see and pay this price."
ARCHIVE_NOTICE = "Archives the plan: it can no longer be bought. Existing subscribers keep it."

MEMBERSHIP_TOOLS: tuple[Tool, ...] = (
    read(
        "list_membership_tiers",
        "List membership tiers",
        f"List the membership tiers of an organization. {ORG}",
        "list_membership_tiers",
    ),
    write(
        "create_membership_tier",
        "Create a membership tier",
        f"Create a membership tier. {ORG} Then add a plan with create_membership_plan.",
        "create_membership_tier",
        "POST",
    ),
    write(
        "update_membership_tier",
        "Update a membership tier",
        f"Change a membership tier. {ORG} {TIER}",
        "update_membership_tier",
        "PUT",
    ),
    write(
        "reorder_membership_tiers",
        "Reorder membership tiers",
        f"Set the display order of the tiers: pass every tier id in the new order. {ORG}",
        "reorder_membership_tiers",
        "PATCH",
    ),
    read(
        "list_membership_plans",
        "List membership plans",
        f"List the subscription plans of an organization. {ORG}",
        "list_organization_plans",
    ),
    write(
        "create_membership_plan",
        "Create a membership plan",
        f"Add a paid subscription plan to a tier. {ORG} {TIER} Needs confirm=true.",
        "create_subscription_plan",
        "POST",
        confirm=always(PLAN_NOTICE),
    ),
    write(
        "update_membership_plan",
        "Update a membership plan",
        f"Change a plan. {ORG} {PLAN} Needs confirm=true.",
        "update_subscription_plan",
        "PATCH",
        confirm=always(PLAN_NOTICE),
    ),
    write(
        "archive_membership_plan",
        "Archive a membership plan",
        f"Stop selling a plan. {ORG} {PLAN} Needs confirm=true.",
        "archive_subscription_plan",
        "POST",
        destructive=True,
        idempotent=True,
        confirm=always(ARCHIVE_NOTICE),
    ),
)
