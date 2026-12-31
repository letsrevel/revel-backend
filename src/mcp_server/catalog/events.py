"""Event tools: read, create, edit, status changes, tags."""

import typing as t

from mcp_server.catalog.base import (
    EVENT,
    ORG,
    always,
    read,
    when_any,
    write,
)
from mcp_server.tool import Tool
from notifications.signals.event import EVENT_UPDATE_FIELDS

PUBLISH_NOTICE = (
    "Publishes the event: it becomes visible and purchasable, and staff, members (public events), invitees, "
    "ticket holders and followers are notified."
)
UNPUBLISH_NOTICE = "Moves the event back to draft: it disappears for everyone except staff and sales stop."
CLOSE_NOTICE = "Closes the event: ticket sales and sign-ups stop. The event stays visible."
CANCEL_NOTICE = (
    "Cancels the event: participants and staff are notified and pending waitlist offers end. "
    "Unpaid reservations, online and offline, are cancelled and do not come back when the event is reopened. "
    "This tool never refunds paid tickets."
)
NOTIFY_NOTICE = "Staff and participants are notified of the update (a draft or cancelled event notifies nobody)."
UPDATE_NOTICE = (
    "Changes a field that attendees see. A change of `visibility` can expose the event publicly. "
    "Closing the waitlist ends pending waitlist offers. More "
    "capacity (`max_attendees` or `venue_id`) sends offers to people on the waitlist, and `event_type` can open "
    "attendance."
)

#: Event fields that need a confirmation: attendees see the change.
CONFIRM_EVENT_FIELDS = (
    *EVENT_UPDATE_FIELDS,
    "visibility",
    "visibility_settings",
    "waitlist_open",
    "max_attendees",
    "venue_id",
    "event_type",
)

PASS_LINKS_NOTICE = "Links series passes to this event: pass holders get tickets for it and are notified."

WAITLIST_NOTICE = (
    "Changes how the waitlist sends offers. Opening it, or setting a time window, cutoff date or batch size, can "
    "send offers to people on the waitlist within the hour. Closing it ends every pending offer."
)
#: The settings that open, close, start or widen waitlist offers. ``waitlist_lottery_mode`` only changes the order.
WAITLIST_OFFER_FIELDS = ("waitlist_open", "waitlist_time_window", "waitlist_cutoff_date", "waitlist_batch_size")


def _update_event_confirm(args: dict[str, t.Any]) -> str | None:
    """Confirm a change that attendees see, and new series pass links.

    Links are only added: an empty or null ``series_pass_links`` changes nothing, so it needs no confirm.
    """
    notices = []
    if any(k in args for k in CONFIRM_EVENT_FIELDS):
        if any(k in args for k in EVENT_UPDATE_FIELDS):
            notices.append(NOTIFY_NOTICE)
        notices.append(UPDATE_NOTICE)
    if args.get("series_pass_links"):
        notices.append(PASS_LINKS_NOTICE)
    return " ".join(notices) or None


_STATUS_HIDDEN = frozenset({"cancellation_reason"})
#: A status that never makes the event live never needs a more visible org (#1882).
_NOT_LIVE_HIDDEN = frozenset({"cancellation_reason", "org_visibility"})

EVENT_TOOLS: tuple[Tool, ...] = (
    read(
        "get_event",
        "Get an event (organizer view)",
        f"Full detail of one event of your organization, drafts included. {EVENT} The result has a `version`.",
        "get_event_admin",
    ),
    read(
        "list_my_events",
        "List my events",
        "List your upcoming events: those of the organizations you own or staff (drafts included) and those you "
        "attend or are invited to. Filter by `organization` (an organization id from list_my_organizations), "
        "`search` or `include_past`. Read `id` for other tools.",
        "dashboard_events",
    ),
    read(
        "search_public_events",
        "Search public events",
        "Search the public events anyone can see. No sign-in data is used.",
        "list_events",
        anonymous=True,
    ),
    read(
        "get_public_event",
        "Get a public event",
        "Public detail of one OPEN event, as an anonymous visitor sees it. Drafts are not visible here: use "
        "get_event for those.",
        "get_event",
        anonymous=True,
    ),
    read(
        "preview_event_cancellation_refunds",
        "Preview event cancellation refunds",
        f"Show what cancelling an event would refund. Counts and sums only. {EVENT}",
        "event_cancellation_refund_preview",
        drop=frozenset({"available_balance"}),
    ),
    read(
        "get_waitlist_settings",
        "Get waitlist settings",
        f"Waitlist settings of an event. {EVENT}",
        "get_waitlist_settings",
    ),
    write(
        "update_waitlist_settings",
        "Update waitlist settings",
        f"Change the waitlist of an event. {EVENT} Needs confirm=true unless only `waitlist_lottery_mode` is sent.",
        "update_waitlist_settings",
        "PATCH",
        confirm=when_any(WAITLIST_NOTICE, *WAITLIST_OFFER_FIELDS),
    ),
    write(
        "create_event",
        "Create a draft event",
        f"Create an event in an organization. It is always a DRAFT: nothing is public and nobody is notified. "
        f"{ORG} Then add ticket tiers, then call publish_event. Send `visibility` and `event_type` explicitly.",
        "create_event",
        "POST",
        hidden=frozenset({"status", "org_visibility"}),  # always a DRAFT: never needs a more visible org (#1882)
    ),
    write(
        "update_event",
        "Update an event",
        f"Change fields of an event. Send only what changes. {EVENT} Changing the name, times, address, city, "
        "visibility or waitlist, or linking series passes, needs confirm=true after the user agrees to the preview. "
        "Pass the `version` from get_event to refuse the update if the event changed meanwhile.",
        "edit_event",
        "PUT",
        confirm=_update_event_confirm,
    ),
    write(
        "update_event_schedule",
        "Update the event schedule",
        f"Replace the sessions (agenda) of an event. {EVENT} "
        "`sessions` is required; an empty list clears the schedule.",
        "update_event_schedule",
        "PUT",
    ),
    write(
        "update_event_faq",
        "Update the event FAQ",
        f"Replace the whole FAQ list of an event, in order. {EVENT} "
        "Each entry is a public plain-text `question` (1-200 characters) and a markdown `answer` (up to 2000), "
        "at most 50 entries; an empty list clears it. "
        "Pass the `version` from get_event to refuse the update if the event changed meanwhile.",
        "update_event_faq",
        "PUT",
    ),
    write(
        "update_event_slug",
        "Change the event slug",
        f"Change the URL slug of an event. {EVENT}",
        "edit_event_slug",
        "PATCH",
    ),
    write(
        "duplicate_event",
        "Duplicate an event",
        f"Copy an event (tiers included) under a new name and start. The copy is a DRAFT. {EVENT}",
        "duplicate_event",
        "POST",
        idempotent=False,
    ),
    write(
        "publish_event",
        "Publish event",
        f"Open a draft event: it becomes visible and tickets go on sale. {EVENT} Do it last, after the tiers "
        "exist. Needs confirm=true after the user agrees to the preview.",
        "update_event_status",
        "POST",
        idempotent=True,
        fixed={"status": "open", "refund_tickets": False},
        hidden=_STATUS_HIDDEN,
        confirm=always(PUBLISH_NOTICE),
    ),
    write(
        "unpublish_event",
        "Unpublish event",
        f"Move an event back to draft: it is hidden from the public. {EVENT} Needs confirm=true.",
        "update_event_status",
        "POST",
        destructive=True,
        idempotent=True,
        fixed={"status": "draft", "refund_tickets": False},
        hidden=_NOT_LIVE_HIDDEN,
        confirm=always(UNPUBLISH_NOTICE),
    ),
    write(
        "close_event",
        "Close event",
        f"Close an event: sales and sign-ups stop. {EVENT} Needs confirm=true.",
        "update_event_status",
        "POST",
        destructive=True,
        idempotent=True,
        fixed={"status": "closed", "refund_tickets": False},
        hidden=_STATUS_HIDDEN,
        confirm=always(CLOSE_NOTICE),
    ),
    write(
        "cancel_event",
        "Cancel event",
        f"Cancel an event and tell the participants. Optional `cancellation_reason`. {EVENT} No refund is "
        "made by this tool. Needs confirm=true.",
        "update_event_status",
        "POST",
        destructive=True,
        idempotent=True,
        fixed={"status": "cancelled", "refund_tickets": False},
        hidden=frozenset({"org_visibility"}),
        confirm=always(CANCEL_NOTICE),
    ),
    write(
        "add_event_tags",
        "Add event tags",
        f"Add tags to an event. {EVENT}",
        "add_event_tags",
        "POST",
        idempotent=True,
    ),
    write(
        "remove_event_tags",
        "Remove event tags",
        f"Remove tags from an event. {EVENT}",
        "remove_event_tags",
        "POST",
        destructive=True,
        idempotent=True,
    ),
)
