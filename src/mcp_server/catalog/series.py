"""Event series and recurring series tools."""

import typing as t

from mcp_server.catalog.base import (
    ORG,
    SERIES,
    always,
    read,
    when_true,
    write,
)
from mcp_server.tool import Tool

RECURRING = "`series_id` is the series id from create_recurring_series or list_my_event_series."
GENERATE_NOTICE = (
    "Creates the next occurrences now. When the series auto-publishes, they are OPEN at once: visible and "
    "purchasable, and staff, members and followers receive one digest notification."
)
RESUME_NOTICE = (
    "Resumes the series and creates occurrences. When the series auto-publishes, they are OPEN at once: "
    "visible and purchasable, and people are notified."
)
CANCEL_OCCURRENCE_NOTICE = (
    "Cancels one occurrence of the series: its participants and staff are notified. Unpaid reservations, online and "
    "offline, are cancelled and do not come back when the event is reopened."
)
AUTO_PUBLISH_NOTICE = (
    "Creates the series with auto_publish on: every occurrence is OPEN at once (visible and purchasable) and "
    "staff, members and followers receive one digest notification."
)

TEMPLATE_NOTICE = (
    "Copies the change to future occurrences: a change of name, address, visibility or event type (who can "
    "attend) can make them public or change what attendees see."
)
TEMPLATE_WAITLIST_NOTICE = (
    "Copies the waitlist or capacity change to future occurrences. Closing the waitlist revokes pending waitlist "
    "offers. More capacity or an open waitlist can send offers to people on the waitlist."
)
RECURRENCE_NOTICE = (
    "Changes the series auto_publish setting: with it on, every new occurrence is OPEN at once (visible and "
    "purchasable) and staff, members and followers receive a digest notification."
)
SCHEDULE_NOTICE = (
    "Changes which occurrences the series creates. When the series auto-publishes, the next run creates the new "
    "occurrences OPEN (visible and purchasable) and staff, members and followers receive a digest notification."
)


def _changes_recurrence(args: dict[str, t.Any]) -> str | None:
    """Confirm when auto_publish turns on, or when the rule or window changes.

    The stored ``auto_publish`` is not known here (a confirm sees only the arguments), so a rule or window change
    is gated whatever its value: on an auto-publishing series it leads to new OPEN occurrences and a digest.
    """
    notices = []
    if when_true(RECURRENCE_NOTICE, "auto_publish")(args) is not None:
        notices.append(RECURRENCE_NOTICE)
    if any(k in args for k in ("recurrence", "generation_window_weeks")):
        notices.append(SCHEDULE_NOTICE)
    return " ".join(notices) or None


def _propagates_visible_change(args: dict[str, t.Any]) -> str | None:
    """Confirm when the template change touches what attendees see.

    Visibility and event type always matter: every future generation copies the template, even with
    ``propagate`` omitted.
    Name, address, waitlist and capacity matter only when copied to existing occurrences now.
    """
    if any(k in args for k in ("visibility", "visibility_settings", "event_type")):
        return TEMPLATE_NOTICE
    propagate = args.get("propagate")
    if propagate is None or propagate == "none":
        return None
    notices = []
    if any(k in args for k in ("name", "address")):
        notices.append(TEMPLATE_NOTICE)
    if any(k in args for k in ("waitlist_open", "max_attendees")):
        notices.append(TEMPLATE_WAITLIST_NOTICE)
    return " ".join(notices) or None


SERIES_TOOLS: tuple[Tool, ...] = (
    write(
        "create_event_series",
        "Create an event series",
        f"Create a plain event series (a named group of events). {ORG}",
        "create_event_series",
        "POST",
    ),
    write(
        "update_event_series",
        "Update an event series",
        f"Change the name or description of a series. {SERIES}",
        "edit_event_series",
        "PUT",
    ),
    write(
        "update_series_faq",
        "Update the series FAQ",
        f"Replace the whole FAQ list of a series, in order: the series page shows it. {SERIES} "
        "Each entry is a public plain-text `question` (1-200 characters) and a markdown `answer` (up to 2000), "
        "at most 50 entries; an empty list clears it. "
        "Pass the `version` from get_public_event_series, or from your previous FAQ update for a non-public series, "
        "to refuse the update if the series changed meanwhile.",
        "update_event_series_faq",
        "PUT",
    ),
    write(
        "add_event_series_tags",
        "Add series tags",
        f"Add tags to a series. {SERIES}",
        "add_event_series_tags",
        "POST",
        idempotent=True,
    ),
    write(
        "remove_event_series_tags",
        "Remove series tags",
        f"Remove tags from a series. {SERIES}",
        "remove_event_series_tags",
        "POST",
        destructive=True,
        idempotent=True,
    ),
    write(
        "create_recurring_series",
        "Create a recurring series",
        f"Create a series that repeats an event template on a recurrence rule. {ORG} The template event must be "
        "a draft. With auto_publish=true the occurrences open at once: that needs confirm=true.",
        "create_recurring_event",
        "POST",
        confirm=when_true(AUTO_PUBLISH_NOTICE, "auto_publish"),
    ),
    read(
        "get_series_detail",
        "Get a recurring series",
        f"Recurrence rule and state of a recurring series. {ORG} {RECURRING}",
        "get_series_detail",
    ),
    read(
        "get_series_template_event",
        "Get the series template event",
        f"The template event that a recurring series copies. {ORG} {RECURRING}",
        "get_series_template_event",
    ),
    read(
        "get_series_drift",
        "Get series drift",
        f"Shows which occurrences differ from the series template. {ORG} {RECURRING}",
        "get_series_drift",
    ),
    write(
        "update_series_template",
        "Update the series template",
        f"Change the template of a recurring series. Set `propagate` to copy it to future occurrences. {ORG} "
        f"{RECURRING}",
        "update_series_template",
        "PATCH",
        confirm=_propagates_visible_change,
    ),
    write(
        "update_series_recurrence",
        "Update the series recurrence",
        f"Change the recurrence rule, auto_publish or generation window. {ORG} {RECURRING} "
        "Turning auto_publish on, or changing the rule or the window, needs confirm=true.",
        "update_series_recurrence",
        "PATCH",
        confirm=_changes_recurrence,
    ),
    write(
        "pause_series",
        "Pause a recurring series",
        f"Stop the series from creating new occurrences. {ORG} {RECURRING}",
        "pause_series",
        "POST",
        idempotent=True,
    ),
    write(
        "generate_series_events",
        "Generate series occurrences",
        f"Create occurrences of a recurring series now. {ORG} {RECURRING} Needs confirm=true.",
        "generate_series_events",
        "POST",
        confirm=always(GENERATE_NOTICE),
    ),
    write(
        "resume_series",
        "Resume a recurring series",
        f"Resume a paused series. {ORG} {RECURRING} Needs confirm=true.",
        "resume_series",
        "POST",
        idempotent=True,
        confirm=always(RESUME_NOTICE),
    ),
    write(
        "cancel_series_occurrence",
        "Cancel a series occurrence",
        f"Cancel one occurrence by its date and tell its participants. {ORG} {RECURRING} Needs confirm=true.",
        "cancel_series_occurrence",
        "POST",
        destructive=True,
        confirm=always(CANCEL_OCCURRENCE_NOTICE),
    ),
)
