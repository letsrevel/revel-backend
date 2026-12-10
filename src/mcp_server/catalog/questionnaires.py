"""Questionnaire DEFINITION tools. Submissions and their evaluation are never exposed (hard rule 2)."""

from mcp_server.catalog.base import always, read, when_any, when_equals, write
from mcp_server.tool import Tool

Q = "`org_questionnaire_id` is the questionnaire id from list_questionnaires."
REPLACES = "This replaces every field: send the current value of each field you keep."
PUBLISH_NOTICE = "Publishes the questionnaire: users can answer it from now on."
REPLACE_EVENTS_NOTICE = "Replaces the events this questionnaire applies to. Events left out of the list are unassigned."
REPLACE_SERIES_NOTICE = "Replaces the series this questionnaire applies to. Series left out of the list are unassigned."
PREVIEW_PERM = "The preview needs permission to evaluate questionnaires."
SCREENING_NOTICE = "Changes how applicants are screened: the evaluation settings of the questionnaire change."

#: The preview read: the questionnaire as it is now, with its current events and series. It needs the
#: evaluate_questionnaire permission; without it the preview fails closed (no preview, nothing written).
GET_PREVIEW = (("get_org_questionnaire", ("org_questionnaire_id",)),)

QUESTIONNAIRE_TOOLS: tuple[Tool, ...] = (
    read(
        "list_questionnaires",
        "List questionnaires",
        "List the questionnaires of your organizations. Filter by `organization_id`, `event_id` or "
        "`event_series_id`. Read `id` for the other questionnaire tools.",
        "list_org_questionnaires",
        drop=frozenset({"pending_evaluations_count"}),
    ),
    read(
        "get_questionnaire",
        "Get a questionnaire",
        f"The definition of one questionnaire: sections, questions and options. {Q}",
        "get_org_questionnaire",
    ),
    write(
        "create_questionnaire",
        "Create a questionnaire",
        "Create a questionnaire definition in an organization (`organization_id` from list_my_organizations). "
        "It is a DRAFT: publish it with set_questionnaire_status. Then assign it to an event.",
        "create_questionnaire",
        "POST",
        hidden=frozenset({"status"}),
    ),
    write(
        "update_questionnaire",
        "Update a questionnaire",
        f"Change the settings of a questionnaire. {Q} Changing the evaluation settings or the type needs confirm=true.",
        "update_org_questionnaire",
        "PUT",
        confirm=when_any(
            SCREENING_NOTICE,
            "requires_evaluation",
            "evaluation_mode",
            "min_score",
            "llm_guidelines",
            "members_exempt",
            "questionnaire_type",
            "per_event",
        ),
    ),
    write(
        "duplicate_questionnaire",
        "Duplicate a questionnaire",
        f"Copy a questionnaire under a new name. The copy is a draft. {Q}",
        "duplicate_org_questionnaire",
        "POST",
    ),
    write(
        "set_questionnaire_status",
        "Set questionnaire status",
        f"Set the status of a questionnaire (draft, ready, published). {Q} Publishing needs confirm=true.",
        "update_questionnaire_status",
        "POST",
        idempotent=True,
        confirm=when_equals(PUBLISH_NOTICE, "status", "published"),
    ),
    write(
        "create_questionnaire_section",
        "Add a questionnaire section",
        f"Add a section to a questionnaire. {Q}",
        "create_section",
        "POST",
    ),
    write(
        "update_questionnaire_section",
        "Update a questionnaire section",
        f"Change a section. {Q} `section_id` is in get_questionnaire. {REPLACES}",
        "update_section",
        "PUT",
        require_body=True,
    ),
    write(
        "create_multiple_choice_question",
        "Add a multiple-choice question",
        f"Add a multiple-choice question with its options. {Q}",
        "create_mc_question",
        "POST",
    ),
    write(
        "update_multiple_choice_question",
        "Update a multiple-choice question",
        f"Change a multiple-choice question. {Q} `question_id` is in get_questionnaire. {REPLACES}",
        "update_mc_question",
        "PUT",
        require_body=True,
    ),
    write(
        "create_multiple_choice_option",
        "Add an answer option",
        f"Add an option to a multiple-choice question. {Q} `question_id` is in get_questionnaire.",
        "create_mc_option",
        "POST",
    ),
    write(
        "update_multiple_choice_option",
        "Update an answer option",
        f"Change an option. {Q} `option_id` is in get_questionnaire. {REPLACES}",
        "update_mc_option",
        "PUT",
        require_body=True,
    ),
    write(
        "create_free_text_question",
        "Add a free-text question",
        f"Add a free-text question. {Q}",
        "create_ft_question",
        "POST",
    ),
    write(
        "update_free_text_question",
        "Update a free-text question",
        f"Change a free-text question. {Q} `question_id` is in get_questionnaire. {REPLACES}",
        "update_ft_question",
        "PUT",
        require_body=True,
    ),
    write(
        "create_file_upload_question",
        "Add a file-upload question",
        f"Add a question that asks for a file. {Q}",
        "create_fu_question",
        "POST",
    ),
    write(
        "update_file_upload_question",
        "Update a file-upload question",
        f"Change a file-upload question. {Q} `question_id` is in get_questionnaire. {REPLACES}",
        "update_fu_question",
        "PUT",
        require_body=True,
    ),
    write(
        "assign_questionnaire_to_event",
        "Assign a questionnaire to an event",
        f"Make attendees answer this questionnaire for an event. {Q} `event_id` is from list_my_events.",
        "assign_questionnaire_event",
        "POST",
        idempotent=True,
    ),
    write(
        "assign_questionnaire_to_series",
        "Assign a questionnaire to a series",
        f"Make attendees answer this questionnaire for every event of a series. {Q} `series_id` is from "
        "list_my_event_series.",
        "assign_questionnaire_event_series",
        "POST",
        idempotent=True,
    ),
    write(
        "set_questionnaire_events",
        "Set the events of a questionnaire",
        f"Set exactly which events use this questionnaire: pass every event id to keep. {Q} "
        f"Needs confirm=true. {PREVIEW_PERM}",
        "replace_questionnaire_events",
        "PUT",
        destructive=True,
        confirm=always(REPLACE_EVENTS_NOTICE),
        preview=GET_PREVIEW,
    ),
    write(
        "set_questionnaire_series",
        "Set the series of a questionnaire",
        f"Set exactly which event series use this questionnaire: pass every series id to keep. {Q} "
        f"Needs confirm=true. {PREVIEW_PERM}",
        "replace_questionnaire_event_series",
        "PUT",
        destructive=True,
        confirm=always(REPLACE_SERIES_NOTICE),
        preview=GET_PREVIEW,
    ),
)
