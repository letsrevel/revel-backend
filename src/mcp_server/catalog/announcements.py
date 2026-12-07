"""Announcement tools. Sending and scheduling are confirm-gated; the preview shows the recipient COUNT only."""

from mcp_server.catalog.base import ORG, always, read, write
from mcp_server.tool import Tool

ANN = "`announcement_id` is the announcement id from list_announcements."
SEND_NOTICE = "Sends the announcement now to everyone in its audience."
SCHEDULE_NOTICE = "Schedules the announcement: it goes to everyone in its audience at the set time."
#: ``(url_name, path argument names)`` of the read that adds the recipient count to the preview.
COUNT_PREVIEW = ("get_announcement_recipient_count", ("slug", "announcement_id"))

ANNOUNCEMENT_TOOLS: tuple[Tool, ...] = (
    read(
        "list_announcements",
        "List announcements",
        f"List the announcements of an organization. {ORG}",
        "list_announcements",
    ),
    read("get_announcement", "Get an announcement", f"Detail of one announcement. {ORG} {ANN}", "get_announcement"),
    read(
        "get_announcement_recipient_count",
        "Count announcement recipients",
        f"How many people an announcement would reach. It returns a count, never names. {ORG} {ANN}",
        "get_announcement_recipient_count",
    ),
    write(
        "create_announcement",
        "Create an announcement draft",
        f"Create a DRAFT announcement. Nothing is sent. {ORG} Then call send_announcement or schedule_announcement.",
        "create_announcement",
        "POST",
    ),
    write(
        "update_announcement",
        "Update an announcement draft",
        f"Change a draft announcement. {ORG} {ANN}",
        "update_announcement",
        "PUT",
    ),
    write(
        "send_announcement",
        "Send an announcement",
        f"Send a draft announcement now. {ORG} {ANN} Needs confirm=true: the preview shows how many people receive it.",
        "send_announcement",
        "POST",
        idempotent=False,
        confirm=always(SEND_NOTICE),
        preview=COUNT_PREVIEW,
    ),
    write(
        "schedule_announcement",
        "Schedule an announcement",
        f"Send a draft announcement at a later time. {ORG} {ANN} Needs confirm=true: the preview shows how many "
        "people receive it.",
        "schedule_announcement",
        "POST",
        idempotent=False,
        confirm=always(SCHEDULE_NOTICE),
        preview=COUNT_PREVIEW,
    ),
)
