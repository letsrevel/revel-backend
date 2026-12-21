"""Delete, clear, unassign and remove tools (#1762). Each one needs confirm=true and shows a notice first.

Every tool is ``destructive`` and gated by ``always``: the first call returns a preview (the notice and, where a
scoped READ route exists, a READ of the thing that goes away), the second call, with ``confirm=true``, runs
the route. The preview reads never return a person field: ``drop`` still applies and the guard tests walk
their schemas. Deleting a person's data (members, invitations, RSVPs, waitlist) is not here.
"""

from mcp_server.catalog.base import EVENT, ORG, SERIES, always, write
from mcp_server.catalog.potluck import DROP_NOTE
from mcp_server.tool import Tool

CONFIRM = "Needs confirm=true."
TIER = "`tier_id` is the tier id from list_ticket_tiers."
PASS = "`pass_id` is the pass id from list_series_passes."
CODE = "`code_id` is the discount code id from list_discount_codes."
VENUE = "`venue_id` is the venue id from list_venues. `sector_id` is the sector id from list_venue_sectors."
Q = "`org_questionnaire_id` is the questionnaire id from list_questionnaires."
IN_Q = "`section_id`, `question_id` and `option_id` are in get_questionnaire."
ITEM = "`item_id` is the potluck item id from list_potluck_items."

#: Reads that show the thing a delete removes. Path names are the arguments of the delete tool.
EVENT_TIERS = (("list_ticket_tiers", ("event_id",)),)
SERIES_PASSES = (("admin_list_series_passes", ("series_id",)),)
GET_ANNOUNCEMENT = (("get_announcement", ("slug", "announcement_id")),)
GET_VENUE = (("get_organization_venue", ("slug", "venue_id")),)
GET_SECTOR = (("get_venue_sector", ("slug", "venue_id", "sector_id")),)
VENUE_CATEGORIES = (("list_venue_price_categories", ("slug", "venue_id")),)
GET_CODE = (("get_discount_code", ("slug", "code_id")),)
ORG_PLANS = (("list_organization_plans", ("slug",)),)
ORG_MEMBERSHIP_TIERS = (("list_membership_tiers", ("slug",)),)
GET_RESOURCE = (("get_organization_resource", ("slug", "resource_id")),)
GET_EVENT = (("get_event_admin", ("event_id",)),)
GET_Q = (("get_org_questionnaire", ("org_questionnaire_id",)),)
POTLUCK = (("list_potluck_items", ("event_id",)),)

QUESTIONNAIRE_PART = (
    "Deletes it for good, with everything inside it. Refused when the questionnaire has submitted answers."
)

DELETE_TOOLS: tuple[Tool, ...] = (
    # --- tickets -----------------------------------------------------------------------------------------------
    write(
        "delete_ticket_tier",
        "Delete a ticket tier",
        f"Delete a ticket tier that nobody holds a ticket of. {EVENT} {TIER} {CONFIRM}",
        "delete_ticket_tier",
        "DELETE",
        destructive=True,
        confirm=always(
            "Deletes the ticket tier for good. Refused when people hold tickets of it: pause its sales instead. "
            "A discount code limited only to this tier is deactivated. Unfinished checkouts of this tier are lost."
        ),
        preview=EVENT_TIERS,
    ),
    write(
        "delete_series_pass",
        "Delete a series pass",
        f"Delete a series pass that nobody holds. {SERIES} {PASS} {CONFIRM}",
        "delete_series_pass",
        "DELETE",
        destructive=True,
        confirm=always("Deletes the series pass for good. Refused while anyone holds it."),
        preview=SERIES_PASSES,
    ),
    write(
        "remove_series_pass_tier_link",
        "Remove an event from a series pass",
        f"Stop a series pass from covering one event. {SERIES} {PASS} `event_id` is the covered event. {CONFIRM}",
        "remove_series_pass_tier_link",
        "DELETE",
        destructive=True,
        confirm=always("The pass stops covering this event. Refused while anyone holds the pass."),
        preview=SERIES_PASSES,
    ),
    write(
        "delete_discount_code",
        "Delete a discount code",
        f"Delete a discount code. {ORG} {CODE} {CONFIRM}",
        "delete_discount_code",
        "DELETE",
        destructive=True,
        confirm=always("Deletes the discount code for good. A code that was used is only deactivated and stays."),
        preview=GET_CODE,
    ),
    # --- events and series -----------------------------------------------------------------------------------------
    write(
        "delete_event",
        "Delete an event",
        f"Delete an event that has no issued ticket. To stop an event that has tickets, cancel it instead. "
        f"{EVENT} {CONFIRM}",
        "delete_event",
        "DELETE",
        destructive=True,
        confirm=always(
            "Deletes the event for good, with its ticket tiers, questionnaire links, RSVPs, invitations, waitlist, "
            "potluck items, announcements and polls with their questions and votes. "
            "A discount code limited only to this event or its tiers is deactivated. "
            "Refused when the event has a sold, checked-in or cancelled ticket, or when it has not ended and people "
            "RSVPed yes or maybe: cancel the event instead. Unfinished checkouts are lost."
        ),
        # What goes: the event (with attendee_count) and its tiers (with their counts). Counts only, no person data.
        preview=GET_EVENT + EVENT_TIERS,
    ),
    write(
        "delete_event_series",
        "Delete an event series",
        f"Delete an event series with its events. To stop events that have tickets, cancel them instead. {SERIES} "
        f"{CONFIRM}",
        "delete_event_series",
        "DELETE",
        destructive=True,
        confirm=always(
            "Deletes the event series for good, with its series passes and its events. Each event goes with its "
            "ticket tiers, questionnaire links, RSVPs, invitations, waitlist, potluck items, announcements and polls "
            "with their questions and votes. "
            "A discount code limited only to this series, its events or their tiers is deactivated. Refused when an "
            "event of the series has a sold, checked-in or cancelled ticket, or has not ended and people RSVPed yes "
            "or maybe (cancel those events instead), or when a series pass of it was ever held, even if the holder "
            "cancelled: such a series cannot be deleted. Unfinished checkouts are lost."
        ),
    ),
    # --- announcements and resources ---------------------------------------------------------------------------------
    write(
        "delete_announcement",
        "Delete an announcement",
        f"Delete a draft or scheduled announcement. {ORG} `announcement_id` is from list_announcements. {CONFIRM}",
        "delete_announcement",
        "DELETE",
        destructive=True,
        confirm=always(
            "Deletes the announcement for good. A scheduled one is never sent. A sent announcement cannot be deleted."
        ),
        preview=GET_ANNOUNCEMENT,
    ),
    write(
        "delete_organization_resource",
        "Delete a resource",
        f"Delete a resource of an organization. {ORG} `resource_id` is from list_organization_resources. {CONFIRM}",
        "delete_organization_resource",
        "DELETE",
        destructive=True,
        confirm=always("Deletes the resource for good. It disappears from every event, series and page that shows it."),
        preview=GET_RESOURCE,
    ),
    # --- venues ------------------------------------------------------------------------------------------------------
    write(
        "delete_venue",
        "Delete a venue",
        f"Delete a venue with all its sectors and seats. {ORG} `venue_id` is from list_venues. {CONFIRM}",
        "delete_organization_venue",
        "DELETE",
        destructive=True,
        confirm=always(
            "Deletes the venue with all its sectors and seats for good. Refused when a seat was ever sold or is on "
            "hold. Events, tickets and ticket tiers that use it lose the venue."
        ),
        preview=GET_VENUE,
    ),
    write(
        "delete_venue_sector",
        "Delete a venue sector",
        f"Delete a sector with all its seats. {ORG} {VENUE} {CONFIRM}",
        "delete_venue_sector",
        "DELETE",
        destructive=True,
        confirm=always(
            "Deletes the sector with all its seats for good. Refused when a seat was ever sold or is on hold. "
            "Tickets and ticket tiers that use the sector lose it."
        ),
        preview=GET_SECTOR,
    ),
    write(
        "delete_venue_price_category",
        "Delete a venue price category",
        f"Delete a price category of a venue. {ORG} `venue_id` is from list_venues. `category_id` is from "
        f"list_venue_price_categories. {CONFIRM}",
        "delete_venue_price_category",
        "DELETE",
        destructive=True,
        confirm=always(
            "Deletes the price category for good. Refused while a ticket tier uses it. Seats painted with it lose "
            "their default price category."
        ),
        preview=VENUE_CATEGORIES,
    ),
    write(
        "delete_venue_seats",
        "Delete venue seats",
        f"Delete seats of a sector by label. {ORG} {VENUE} `labels` lists the seat labels. {CONFIRM}",
        "bulk_delete_venue_seats",
        "POST",
        destructive=True,
        idempotent=False,
        confirm=always(
            "Deletes the listed seats for good. If one seat does not exist, was ever sold, or is on hold, no seat "
            "is deleted."
        ),
        preview=GET_SECTOR,
    ),
    # --- membership ------------------------------------------------------------------------------------------------
    write(
        "delete_membership_plan",
        "Delete a membership plan",
        f"Delete a membership plan. To keep its history, archive it instead. {ORG} `plan_id` is from "
        f"list_membership_plans. {CONFIRM}",
        "delete_subscription_plan",
        "DELETE",
        destructive=True,
        confirm=always("Deletes the plan for good. Refused while subscriptions use it."),
        preview=ORG_PLANS,
    ),
    write(
        "delete_membership_tier",
        "Delete a membership tier",
        f"Delete a membership tier and its plans. {ORG} `tier_id` is from list_membership_tiers. {CONFIRM}",
        "delete_membership_tier",
        "DELETE",
        destructive=True,
        confirm=always(
            "Deletes the tier and its plans for good. Members on the tier stay members and lose the tier. Refused "
            "while a membership application or a subscription uses it. "
            "Ticket tiers restricted only to this tier are paused, also on copies. Polls limited only to this tier "
            "become staff-only."
        ),
        preview=ORG_MEMBERSHIP_TIERS,
    ),
    # --- tags ------------------------------------------------------------------------------------------------------
    write(
        "clear_event_tags",
        "Clear event tags",
        f"Remove every tag from an event. {EVENT} {CONFIRM}",
        "clear_event_tags",
        "DELETE",
        destructive=True,
        confirm=always("Removes every tag from the event. The event is harder to find by tag."),
        preview=GET_EVENT,
    ),
    write(
        "clear_event_series_tags",
        "Clear series tags",
        f"Remove every tag from a series. {SERIES} {CONFIRM}",
        "clear_event_series_tags",
        "DELETE",
        destructive=True,
        confirm=always("Removes every tag from the series. The series is harder to find by tag."),
    ),
    write(
        "clear_organization_tags",
        "Clear organization tags",
        f"Remove every tag from an organization. {ORG} {CONFIRM}",
        "clear_organization_tags",
        "DELETE",
        destructive=True,
        confirm=always("Removes every tag from the organization. It is harder to find by tag."),
    ),
    # --- images ----------------------------------------------------------------------------------------------------
    write(
        "remove_event_logo",
        "Remove an event logo",
        f"Remove the logo image of an event. {EVENT} {CONFIRM}",
        "event_delete_logo",
        "DELETE",
        destructive=True,
        confirm=always("Deletes the logo image of the event for good. Upload a new one to get it back."),
        preview=GET_EVENT,
    ),
    write(
        "remove_event_cover_art",
        "Remove an event cover image",
        f"Remove the cover image of an event. {EVENT} {CONFIRM}",
        "event_delete_cover_art",
        "DELETE",
        destructive=True,
        confirm=always("Deletes the cover image of the event for good. Upload a new one to get it back."),
        preview=GET_EVENT,
    ),
    write(
        "remove_series_logo",
        "Remove a series logo",
        f"Remove the logo image of a series. {SERIES} {CONFIRM}",
        "event_series_delete_logo",
        "DELETE",
        destructive=True,
        confirm=always("Deletes the logo image of the series for good. Upload a new one to get it back."),
    ),
    write(
        "remove_series_cover_art",
        "Remove a series cover image",
        f"Remove the cover image of a series. {SERIES} {CONFIRM}",
        "event_series_delete_cover_art",
        "DELETE",
        destructive=True,
        confirm=always("Deletes the cover image of the series for good. Upload a new one to get it back."),
    ),
    write(
        "remove_organization_logo",
        "Remove an organization logo",
        f"Remove the logo image of an organization. {ORG} {CONFIRM}",
        "org_delete_logo",
        "DELETE",
        destructive=True,
        confirm=always("Deletes the logo image of the organization for good. Upload a new one to get it back."),
    ),
    write(
        "remove_organization_cover_art",
        "Remove an organization cover image",
        f"Remove the cover image of an organization. {ORG} {CONFIRM}",
        "org_delete_cover_art",
        "DELETE",
        destructive=True,
        confirm=always("Deletes the cover image of the organization for good. Upload a new one to get it back."),
    ),
    # --- questionnaires ----------------------------------------------------------------------------------------------
    write(
        "delete_questionnaire",
        "Delete a questionnaire",
        f"Delete a questionnaire definition. {Q} {CONFIRM}",
        "delete_org_questionnaire",
        "DELETE",
        destructive=True,
        confirm=always("Deletes the questionnaire from the organization. Events and series stop using it."),
        preview=GET_Q,
    ),
    write(
        "unassign_questionnaire_from_event",
        "Unassign a questionnaire from an event",
        f"Stop one event from using a questionnaire. {Q} `event_id` is from list_my_events. {CONFIRM}",
        "unassign_questionnaire_event",
        "DELETE",
        destructive=True,
        confirm=always("The event stops asking attendees this questionnaire."),
        preview=GET_Q,
    ),
    write(
        "unassign_questionnaire_from_series",
        "Unassign a questionnaire from a series",
        f"Stop one series from using a questionnaire. {Q} `series_id` is from list_my_event_series. {CONFIRM}",
        "unassign_questionnaire_event_series",
        "DELETE",
        destructive=True,
        confirm=always("The series stops asking attendees this questionnaire."),
        preview=GET_Q,
    ),
    write(
        "delete_questionnaire_section",
        "Delete a questionnaire section",
        f"Delete a section with its questions. {Q} {IN_Q} {CONFIRM}",
        "delete_section",
        "DELETE",
        destructive=True,
        confirm=always(f"Deletes the section with all its questions. {QUESTIONNAIRE_PART}"),
        preview=GET_Q,
    ),
    write(
        "delete_questionnaire_mc_question",
        "Delete a multiple-choice question",
        f"Delete a multiple-choice question with its options. {Q} {IN_Q} {CONFIRM}",
        "delete_mc_question",
        "DELETE",
        destructive=True,
        confirm=always(
            "Deletes the question with all its options. Sections and questions that only show for its options are "
            f"deleted too. {QUESTIONNAIRE_PART}"
        ),
        preview=GET_Q,
    ),
    write(
        "delete_questionnaire_ft_question",
        "Delete a free-text question",
        f"Delete a free-text question. {Q} {IN_Q} {CONFIRM}",
        "delete_ft_question",
        "DELETE",
        destructive=True,
        confirm=always(f"Deletes the question. {QUESTIONNAIRE_PART}"),
        preview=GET_Q,
    ),
    write(
        "delete_questionnaire_fu_question",
        "Delete a file-upload question",
        f"Delete a file-upload question. {Q} {IN_Q} {CONFIRM}",
        "delete_fu_question",
        "DELETE",
        destructive=True,
        confirm=always(f"Deletes the question. {QUESTIONNAIRE_PART}"),
        preview=GET_Q,
    ),
    write(
        "delete_questionnaire_mc_option",
        "Delete an answer option",
        f"Delete an option of a multiple-choice question. {Q} {IN_Q} {CONFIRM}",
        "delete_mc_option",
        "DELETE",
        destructive=True,
        confirm=always(
            "Deletes the option. Sections and questions that only show for this option are deleted too. "
            f"{QUESTIONNAIRE_PART}"
        ),
        preview=GET_Q,
    ),
    # --- potluck ---------------------------------------------------------------------------------------------------
    write(
        "delete_potluck_item",
        "Delete a potluck item",
        f"Delete a potluck item, even if someone took it. {EVENT} {ITEM} {CONFIRM}",
        "delete_potluck_item",
        "DELETE",
        destructive=True,
        confirm=always(
            "Deletes the potluck item for good, even if someone took it. "
            "Eligible people at the event get a notification."
        ),
        preview=POTLUCK,
        drop=DROP_NOTE,
    ),
)
