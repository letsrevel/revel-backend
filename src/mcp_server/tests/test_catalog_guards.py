"""Structural guards over the WHOLE tool catalog. They need no database.

Each assertion message names the tool, so a new tool that breaks a hard rule fails with its own name.
"""

import dataclasses
import re
import typing as t

import pytest

from common.authentication import OptionalAuth
from mcp_server import tools
from mcp_server.catalog import AREAS
from mcp_server.catalog.base import DROP_PREFIXES, KEEP_KEYS
from mcp_server.dispatch import operation_id, path_view_for
from mcp_server.tests.catalog_snapshot import SNAPSHOT, every_tool
from mcp_server.tool import Tool
from mcp_server.tools import drop_keys
from oauth.permissions import RequireScope
from oauth.scopes import SCOPES

PERSON_FIELDS: frozenset[str] = frozenset(
    {
        "email",
        "first_name",
        "last_name",
        "display_name",
        "preferred_name",
        "full_name",
        "guest_name",
        "holder_name",
        "holder_email",
        "buyer_name",
        "buyer_email",
        "created_by_name",
        "phone",
        "phone_number",
        "pronouns",
        "bio",
        "telegram_username",
        "user",
        "users",
        "user_id",
        "members",
        "staff",
        "attendees",
        "answers",
        "answer_content",
        "note",
        "private_note",
        "buyer_billing_snapshot",
        "profile_picture",
        "avatar",
    }
)
"""HARD RULE 1 (owner, 2026-12-07): no MCP tool may return data about attendees or other people.

A property in this set, any property that ends in ``_email`` or contains ``telegram``, or a nested schema whose
name matches ``PERSON_SCHEMA``, must not appear in the OUTPUT schema of any tool, unless the tool lists it in
``Tool.drop`` (it is then removed from the result at runtime). A new tool whose route leaks person data fails
this test until the field is dropped or the tool is removed.
"""

PERSON_SCHEMA = re.compile(r"User|Member(?!ship)|Attendee|Staff|Submission|Answer")

#: Reviewed false positives of ``PERSON_SCHEMA``: the schema is an enum about a rule, not about a person.
PERSON_SCHEMA_ALLOWED: frozenset[str] = frozenset({"AttendeeInvoicingCapability"})

#: HARD RULE 2 (owner): no questionnaire evaluation. These routes (and the other submission, approval and
#: application routes) never become tools.
EVAL_URL_NAMES: frozenset[str] = frozenset(
    {
        "list_submissions",
        "get_submission_detail",
        "evaluate_submission",
        "export_submissions",
        "questionnaire_summary",
        "approve_membership_request",
        "reject_membership_request",
        "list_membership_requests",
        "list_membership_applications",
        "get_membership_application",
        "approve_invitation_request",
        "reject_invitation_request",
        "list_invitation_requests",
        "approve_whitelist_request",
        "reject_whitelist_request",
        "list_whitelist_requests",
        "get_whitelist_request",
    }
)
EVAL_PROPERTIES: frozenset[str] = frozenset(
    {"score", "evaluation", "evaluation_result", "submission", "submissions", "answers", "pending_evaluations_count"}
)

#: PUT tools whose every save notifies people again, so a retry is not free. None since #1806.
NOTIFYING_UPDATES: frozenset[str] = frozenset()

#: The delete, clear, unassign and remove tools (#1762): all destructive, all confirm=always;
#: a preview read where an app-token read of the target exists.
DELETE_TOOLS: frozenset[str] = frozenset(tool.name for tool in AREAS["deletes"])

DESTRUCTIVE_TOOLS: frozenset[str] = frozenset(
    {
        "unpublish_event",
        "close_event",
        "cancel_event",
        "remove_event_tags",
        "remove_event_series_tags",
        "remove_organization_tags",
        "cancel_series_occurrence",
        "archive_membership_plan",
        "set_questionnaire_events",
        "set_questionnaire_series",
        *DELETE_TOOLS,
    }
)

CONFIRM_TOOLS: frozenset[str] = frozenset(
    {
        "update_event",
        "update_waitlist_settings",
        "publish_event",
        "unpublish_event",
        "close_event",
        "cancel_event",
        "create_recurring_series",
        "generate_series_events",
        "resume_series",
        "cancel_series_occurrence",
        "create_ticket_tier",
        "update_ticket_tier",
        "block_seats",
        "create_venue_seats",
        "update_venue_seats",
        "update_venue_seat",
        "create_series_pass",
        "create_potluck_item",
        "add_and_claim_potluck_item",
        "claim_potluck_item",
        "unclaim_potluck_item",
        "update_series_pass",
        "set_questionnaire_status",
        "update_questionnaire",
        "create_membership_plan",
        "update_membership_plan",
        "archive_membership_plan",
        "send_announcement",
        "schedule_announcement",
        "update_announcement",
        "update_series_template",
        "update_series_recurrence",
        "update_organization",
        "create_organization_resource",
        "update_organization_resource",
        "set_questionnaire_events",
        "set_questionnaire_series",
        *DELETE_TOOLS,
    }
)

#: The only READ routes a confirmation preview may dispatch (they return a count, never a person).
PREVIEW_URL_NAMES: frozenset[str] = frozenset(
    {
        "get_announcement_recipient_count",
        "get_announcement",
        "get_org_questionnaire",
        "list_ticket_tiers",
        "admin_list_series_passes",
        "get_organization_venue",
        "get_venue_sector",
        "list_venue_price_categories",
        "get_discount_code",
        "list_organization_plans",
        "list_membership_tiers",
        "get_organization_resource",
        "get_event_admin",
        "list_potluck_items",
    }
)

#: The tools whose confirmation preview reads a route: pinned, so no preview drops out of the guard.
PREVIEW_TOOLS: frozenset[str] = frozenset(
    {
        "clear_event_tags",
        "delete_announcement",
        "delete_discount_code",
        "delete_event",
        "delete_membership_plan",
        "delete_membership_tier",
        "delete_organization_resource",
        "delete_potluck_item",
        "delete_questionnaire",
        "delete_questionnaire_ft_question",
        "delete_questionnaire_fu_question",
        "delete_questionnaire_mc_option",
        "delete_questionnaire_mc_question",
        "delete_questionnaire_section",
        "delete_series_pass",
        "delete_ticket_tier",
        "delete_venue",
        "delete_venue_price_category",
        "delete_venue_seats",
        "delete_venue_sector",
        "remove_event_cover_art",
        "remove_event_logo",
        "remove_series_pass_tier_link",
        "schedule_announcement",
        "send_announcement",
        "set_questionnaire_events",
        "set_questionnaire_series",
        "unassign_questionnaire_from_event",
        "unassign_questionnaire_from_series",
        "update_announcement",
    }
)

#: Input properties that can make something public or start a send. A write tool that takes one needs a gate,
#: unless it is listed (with the reason) in ``VISIBILITY_GATE_EXEMPT``.
EXPOSING_PROPERTIES: frozenset[str] = frozenset(
    {"visibility", "auto_publish", "display_on_organization_page", "visibility_settings", "is_active"}
)
#: Reviewed: ``create_event`` only ever creates DRAFT things (nothing is public or sent until a gated publish).
#: The discount code tools take ``is_active``, but a code is usable only by people who hold the code text, and a
#: sector's seats cannot be sold until a ticket tier (a gated tool) links to the sector.
VISIBILITY_GATE_EXEMPT: frozenset[str] = frozenset(
    {"create_event", "create_discount_code", "update_discount_code", "create_venue_sector"}
)

_ALL = tools.TOOLS


def _ids(tool: Tool) -> str:
    return tool.name


def _handler_and_permissions(tool: Tool) -> tuple[t.Any, str, list[t.Any]]:
    """``(operation, handler name, effective permissions)`` of the route a tool runs."""
    for op in path_view_for(tool.url_name).operations:
        if tool.method not in op.methods:
            continue
        get_route_function = getattr(op.view_func, "get_route_function", None)
        if get_route_function is None:
            return op, op.view_func.__name__, []
        route_function = get_route_function()
        route = route_function.route
        perms = list(route.permissions or route_function.api_controller.permission_classes or [])
        return op, route.view_func.__name__, perms
    raise AssertionError(f"{tool.name}: no {tool.method} operation on api:{tool.url_name}")


def _perm_name(perm: t.Any) -> str:
    return str(getattr(perm, "__name__", None) or type(perm).__name__)


# --- (a) route guard ------------------------------------------------------------------------------------------


def test_tool_names_are_unique_and_snake_case() -> None:
    names = [tool.name for tool in _ALL]
    assert len(names) == len(set(names)), "duplicate tool name"
    for name in names:
        assert re.fullmatch(r"[a-z][a-z0-9_]*", name), f"{name}: not snake_case"


def test_areas_cover_the_catalog() -> None:
    assert sum(len(v) for v in AREAS.values()) == len(_ALL)


def test_route_auth_and_permissions(subtests: pytest.Subtests) -> None:
    for tool in every_tool():
        with subtests.test(tool=tool.name):
            op, _handler, perms = _handler_and_permissions(tool)
            assert tool.method in op.methods, f"{tool.name}: ninja route has no {tool.method}"
            operation_id(tool.url_name, tool.method)  # raises when absent
            # Routes that share a path share a PathView: the tool must name the url of its own method's operation.
            assert op.url_name == tool.url_name, f"{tool.name}: {tool.method} on this path is api:{op.url_name}"
            auth = op.auth_callbacks[0] if op.auth_callbacks else None
            if tool.anonymous:
                assert auth is None or isinstance(auth, OptionalAuth), f"{tool.name}: anonymous tool on an authed route"
                assert not tool.write, f"{tool.name}: an anonymous tool must be read-only"
            else:
                from common.authentication import ScopedJWTAuth

                assert isinstance(auth, ScopedJWTAuth), (
                    f"{tool.name}: route auth is {type(auth).__name__}, not ScopedJWTAuth"
                )
            assert not any("NotImpersonated" in _perm_name(p) for p in perms), f"{tool.name}: route has NotImpersonated"
            for perm in perms:
                if isinstance(perm, RequireScope):
                    assert perm.scope in SCOPES, f"{tool.name}: unknown scope {perm.scope}"


# --- (b) person data ------------------------------------------------------------------------------------------


def _response_schema(tool: Tool) -> t.Any:
    responses = tools._spec(tool.url_name, tool.method).operation.get("responses", {})
    schemas = [
        schema
        for code in (200, 201)
        if (schema := responses.get(code, {}).get("content", {}).get("application/json", {}).get("schema")) is not None
    ]
    assert len(schemas) <= 1, (
        f"{tool.name}: declares {len(schemas)} 2xx JSON response schemas; the person-data walk reads one"
    )
    return schemas[0] if schemas else {}


def _is_person_property(prop: str) -> bool:
    return prop in PERSON_FIELDS or prop.endswith("_email") or "telegram" in prop


def _walk_ref(ref: str, drop: frozenset[str], path: str, seen: tuple[str, ...], found: list[str]) -> None:
    name = ref.rsplit("/", 1)[-1]
    if PERSON_SCHEMA.search(name) and name not in PERSON_SCHEMA_ALLOWED:
        found.append(f"{path} -> schema {name}")
    if name not in seen:
        _walk_output(tools._components()[name], drop, path, (*seen, name), found)


def _walk_properties(
    props: dict[str, t.Any], drop: frozenset[str], path: str, seen: tuple[str, ...], found: list[str]
) -> None:
    for prop, sub in props.items():
        if prop in drop:
            continue
        if _is_person_property(prop):
            found.append(f"{path}.{prop}")
        _walk_output(sub, drop, f"{path}.{prop}", seen, found)


def _walk_output(node: t.Any, drop: frozenset[str], path: str, seen: tuple[str, ...], found: list[str]) -> None:
    """Collect person properties and person schema names under ``node`` ($refs followed, cycles cut)."""
    if isinstance(node, list):
        for item in node:
            _walk_output(item, drop, path, seen, found)
    elif isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str) and ref.startswith("#/components/schemas/"):
            _walk_ref(ref, drop, path, seen, found)
            return
        for key, value in node.items():
            if key == "properties" and isinstance(value, dict):
                _walk_properties(value, drop, path, seen, found)
            else:
                _walk_output(value, drop, path, seen, found)


def test_no_person_data_in_output(subtests: pytest.Subtests) -> None:
    for tool in every_tool():
        with subtests.test(tool=tool.name):
            found: list[str] = []
            _walk_output(_response_schema(tool), tool.drop, "", (), found)
            assert not found, f"{tool.name}: person data reachable in the output: {sorted(set(found))}"


def _reachable_properties(node: t.Any, seen: tuple[str, ...], out: set[str]) -> None:
    """Every property name reachable under ``node`` ($refs followed, cycles cut)."""
    if isinstance(node, list):
        for item in node:
            _reachable_properties(item, seen, out)
    elif isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str) and ref.startswith("#/components/schemas/"):
            name = ref.rsplit("/", 1)[-1]
            if name not in seen:
                _reachable_properties(tools._components()[name], (*seen, name), out)
            return
        for key, value in node.items():
            if key == "properties" and isinstance(value, dict):
                out.update(value)
            _reachable_properties(value, seen, out)


def _financial_properties(url_name: str, method: str) -> set[str]:
    leaky = Tool(name="x", title="x", description="x", url_name=url_name, method=method)
    names: set[str] = set()
    _reachable_properties(_response_schema(leaky), (), names)
    return {n for n in names if n.startswith(DROP_PREFIXES) and n not in KEEP_KEYS}


def test_no_financial_identity_in_output(subtests: pytest.Subtests) -> None:
    """A billing_/vat_/tax_/stripe_ property reachable in the output must be removed by the runtime drop."""
    for tool in every_tool():
        with subtests.test(tool=tool.name):
            leaked = sorted(
                name
                for name in _financial_properties(tool.url_name, tool.method)
                if name not in tool.drop and name not in tool.keep and drop_keys({name: 1}, tool.drop, tool.keep) != {}
            )
            assert not leaked, f"{tool.name}: financial identity reachable in the output and not dropped: {leaked}"


#: Drops that are owner decisions but match no person or financial guard pattern: pinned here so removing one fails.
REQUIRED_DROPS: dict[str, frozenset[str]] = {
    "preview_event_cancellation_refunds": frozenset({"available_balance"}),
    "get_seating_availability": frozenset({"my_holds", "my_holds_expire_at"}),
}


@pytest.mark.parametrize("name", sorted(REQUIRED_DROPS))
def test_required_drops_stay(name: str) -> None:
    tool = tools.BY_NAME[name]
    output: set[str] = set()
    _property_names(tools.output_schema(tool), output)
    assert REQUIRED_DROPS[name] <= output, (
        f"{name}: the route no longer returns {sorted(REQUIRED_DROPS[name] - output)}"
    )
    assert REQUIRED_DROPS[name] <= tool.drop, f"{name}: must drop {sorted(REQUIRED_DROPS[name] - tool.drop)}"


def test_only_the_tier_vat_exemption_reason_is_kept_per_tool() -> None:
    kept = {key for tool in _ALL for key in tool.keep}
    assert kept == {"vat_exemption_reason"}
    assert {tool.name for tool in _ALL if tool.keep} == {
        "list_ticket_tiers",
        "create_ticket_tier",
        "update_ticket_tier",
    }


def _kept_owners(node: t.Any, owner: str, keys: frozenset[str], seen: frozenset[str], out: set[str]) -> None:
    """Collect the component names whose own properties include one of ``keys``."""
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str):
            name = ref.rsplit("/", 1)[-1]
            if name not in seen:
                component = tools._openapi()["components"]["schemas"].get(name, {})
                _kept_owners(component, name, keys, seen | {name}, out)
            return
        for key, value in node.items():
            if key == "properties" and isinstance(value, dict):
                if keys & set(value):
                    out.add(owner)
                for prop in value.values():
                    _kept_owners(prop, owner, keys, seen, out)
            else:
                _kept_owners(value, owner, keys, seen, out)
    elif isinstance(node, list):
        for item in node:
            _kept_owners(item, owner, keys, seen, out)


@pytest.mark.parametrize("tool", [tl for tl in _ALL if tl.keep], ids=_ids)
def test_a_kept_key_sits_only_on_the_tier_schema(tool: Tool) -> None:
    """``keep`` works at any depth: a nested organization must never bring its own ``vat_exemption_reason``."""
    owners: set[str] = set()
    responses = tools._spec(tool.url_name, tool.method).operation.get("responses", {})
    _kept_owners(responses, "", tool.keep, frozenset(), owners)
    assert owners, f"{tool.name}: keeps {sorted(tool.keep)} but its output has none"
    assert all(name.startswith("TicketTier") for name in owners), f"{tool.name}: kept key also on {sorted(owners)}"


def test_the_kept_key_guard_sees_the_organization_field() -> None:
    owners: set[str] = set()
    responses = tools._spec("get_organization_admin", "GET").operation.get("responses", {})
    _kept_owners(responses, "", frozenset({"vat_exemption_reason"}), frozenset(), owners)
    assert owners and not all(name.startswith("TicketTier") for name in owners), sorted(owners)


def test_the_financial_guard_catches_the_admin_detail_schema() -> None:
    """The guard is not vacuous: the session-only admin detail carries the financial identity."""
    found = _financial_properties("get_organization_admin", "GET")
    assert {"stripe_account_id", "vat_id", "billing_name"} <= found
    assert drop_keys(dict.fromkeys(found, 1), frozenset({"unrelated"})) == {}


def test_drop_keys_keeps_the_vat_pricing_facts_only() -> None:
    data = {
        "vat_rate": 20,
        "tiers": [{"vat_rate": 10, "vat_exemption_reason": "", "vat_country_mismatch": True, "x": {"vat_rate": 5}}],
        "vat_exemption_reason": "free text",
        "vat_id": "a",
        "vat_id_validated": True,
        "vat_country_code": "AT",
        "billing_name": "b",
        "stripe_account_id": "s",
        "tax_registration_number": "t",
    }
    assert drop_keys(data, frozenset()) == {
        "vat_rate": 20,
        "tiers": [{"vat_rate": 10, "vat_country_mismatch": True, "x": {"vat_rate": 5}}],
    }
    assert drop_keys(data, frozenset({"vat_rate"}))["tiers"][0] == {"vat_country_mismatch": True, "x": {}}


def test_drop_keys_per_tool_keep() -> None:
    data = {"tiers": [{"vat_exemption_reason": "reverse charge", "vat_id": "a"}]}
    keep = frozenset({"vat_exemption_reason"})
    assert drop_keys(data, frozenset(), keep) == {"tiers": [{"vat_exemption_reason": "reverse charge"}]}
    assert drop_keys(data, frozenset()) == {"tiers": [{}]}
    # An explicit entry in ``keys`` wins over ``keep``.
    assert drop_keys(data, keep, keep) == {"tiers": [{}]}
    # The organization payload keeps dropping it: its tool has no ``keep``.
    assert drop_keys({"vat_exemption_reason": "x"}, tools.BY_NAME["list_my_organizations"].drop) == {}


def test_the_profile_route_response_has_no_financial_identity() -> None:
    assert _financial_properties("update_organization_profile", "PATCH") == set()


def test_the_organization_profile_tool_runs_the_app_token_safe_route() -> None:
    tool = tools.BY_NAME["update_organization"]
    assert (tool.url_name, tool.method) == ("update_organization_profile", "PATCH")


def test_write_tools_that_expose_things_have_a_confirm_gate(subtests: pytest.Subtests) -> None:
    write_tools = [tl for tl in every_tool() if tl.write]
    assert write_tools
    assert {tl.name for tl in write_tools} == {tl.name for tl in every_tool() if tl.method != "GET"}
    for tool in write_tools:
        with subtests.test(tool=tool.name):
            names: set[str] = set()
            _property_names(tool.listing()["inputSchema"], names)
            exposing = sorted(names & EXPOSING_PROPERTIES)
            if exposing and tool.name not in VISIBILITY_GATE_EXEMPT:
                assert tool.confirm is not None, f"{tool.name}: takes {exposing} but has no confirm gate"


def test_preview_reads_are_allow_listed_and_person_free(subtests: pytest.Subtests) -> None:
    previewing = [tl for tl in every_tool() if tl.preview]
    assert {tl.name for tl in previewing} == PREVIEW_TOOLS
    for tool in previewing:
        with subtests.test(tool=tool.name):
            found: list[str] = []
            for url_name, _names in tool.preview:
                assert url_name in PREVIEW_URL_NAMES, f"{tool.name}: preview route {url_name} is not allow-listed"
                reader = Tool(
                    name=f"{tool.name}:preview",
                    title="x",
                    description="x",
                    url_name=url_name,
                    method="GET",
                    drop=tool.drop,
                )
                _walk_output(_response_schema(reader), reader.drop, "", (), found)
            assert not found, f"{tool.name}: person data reachable in the preview read: {sorted(set(found))}"


def test_the_person_guard_catches_a_leak() -> None:
    """The walker is not vacuous: a route that returns tickets must be flagged."""
    leaky = Tool(name="leak", title="x", description="x", url_name="list_tickets", method="GET")
    found: list[str] = []
    _walk_output(_response_schema(leaky), leaky.drop, "", (), found)
    assert found, "the walker finds nothing in the ticket list: it is broken"


# --- (c) no questionnaire evaluation -----------------------------------------------------------------------------


def _property_names(node: t.Any, out: set[str]) -> None:
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "properties" and isinstance(value, dict):
                out.update(value)
            _property_names(value, out)
    elif isinstance(node, list):
        for item in node:
            _property_names(item, out)


def test_no_questionnaire_evaluation(subtests: pytest.Subtests) -> None:
    for tool in every_tool():
        with subtests.test(tool=tool.name):
            assert tool.url_name not in EVAL_URL_NAMES, f"{tool.name}: maps to an evaluation route"
            names: set[str] = set()
            _property_names(tool.listing()["inputSchema"], names)
            output: set[str] = set()
            _property_names(tools.output_schema(tool), output)
            names |= output - tool.drop  # a field the tool drops from every result is not exposed
            assert not names & EVAL_PROPERTIES, f"{tool.name}: evaluation fields {sorted(names & EVAL_PROPERTIES)}"


#: Owner rule 2026-12-10 (#1822): answering a questionnaire is a human-in-the-browser action behind Turnstile.
ANSWER_URL_NAMES: frozenset[str] = frozenset({"submit_questionnaire", "submit_membership_questionnaire"})
ANSWER_WORDING = re.compile(
    r"\b(submit|fill (in|out))\b.{0,20}\bquestionnaire"
    # answer/complete only as the tool's own action (sentence start): "Make attendees answer ..." assigns one
    r"|(?:^|[.!?]\s+)(answer|complete)\b.{0,20}\bquestionnaire"
    r"|\bquestionnaire (answers|submissions?)\b"
    r"|\b(submit|give|send|post)\b.{0,15}\banswers\b",
    re.I | re.S,
)


def test_no_tool_answers_a_questionnaire(subtests: pytest.Subtests) -> None:
    for tool in every_tool():
        with subtests.test(tool=tool.name):
            assert tool.url_name not in ANSWER_URL_NAMES, f"{tool.name}: maps to a questionnaire answer route"
            for text in (tool.name.replace("_", " "), tool.title, tool.description):
                assert not ANSWER_WORDING.search(text), (
                    f"{tool.name}: describes answering or submitting a questionnaire"
                )


def test_the_answer_guard_catches_wording() -> None:
    assert ANSWER_WORDING.search("Submit answers to a questionnaire.")
    assert ANSWER_WORDING.search("Complete a questionnaire")
    assert ANSWER_WORDING.search("Answer the questionnaire")
    assert ANSWER_WORDING.search("complete questionnaire")
    assert ANSWER_WORDING.search("Lists things. Answer the questionnaire for me.")
    assert not ANSWER_WORDING.search("Make attendees answer this questionnaire for an event.")
    assert not ANSWER_WORDING.search("Create a questionnaire for an event.")
    assert not ANSWER_WORDING.search("Assign a questionnaire that attendees must complete.")


# --- (d) deletes, write flags, annotations --------------------------------------------------------------------


#: Tag tools that remove a named subset of tags (POST). Reviewed: nothing is lost, add_*_tags puts them back.
REVERSIBLE_REMOVE_TOOLS: frozenset[str] = frozenset(
    {"remove_event_tags", "remove_event_series_tags", "remove_organization_tags"}
)
DELETE_LIKE_PREFIXES = ("delete_", "remove_", "clear_", "unassign_")


def _assert_delete_is_gated(tool: Tool) -> None:
    """Owner rule (#1762): a DELETE route or a delete-like tool needs confirm on every call, and is destructive."""
    if tool.method != "DELETE" and not tool.name.startswith(DELETE_LIKE_PREFIXES):
        return
    # A reversible remove (tags by name) skips only the confirm check, not the destructive flag.
    if tool.name not in REVERSIBLE_REMOVE_TOOLS:
        assert tool.confirm is not None, f"{tool.name}: a delete tool without confirm"
        assert tool.confirm({}), f"{tool.name}: the confirm gate must fire for any arguments"
    assert tool.destructive, f"{tool.name}: a delete tool must be destructive"


def test_delete_guard_flags_a_violating_tool() -> None:
    bare = Tool(name="remove_it", title="t", description="d", url_name="x", method="DELETE", write=True)
    with pytest.raises(AssertionError, match="without confirm"):
        _assert_delete_is_gated(bare)
    named = Tool(name="clear_it", title="t", description="d", url_name="x", method="POST", write=True)
    with pytest.raises(AssertionError, match="without confirm"):
        _assert_delete_is_gated(named)
    sometimes = Tool(
        name="delete_it",
        title="t",
        description="d",
        url_name="x",
        method="DELETE",
        write=True,
        destructive=True,
        confirm=lambda args: "n" if args else None,
    )
    with pytest.raises(AssertionError, match="any arguments"):
        _assert_delete_is_gated(sometimes)
    mild = dataclasses.replace(sometimes, confirm=lambda args: "n", destructive=False)
    with pytest.raises(AssertionError, match="destructive"):
        _assert_delete_is_gated(mild)
    _assert_delete_is_gated(dataclasses.replace(mild, destructive=True))
    # A reversible remove skips only the confirm check: the destructive flag is still required.
    reversible = Tool(
        name="remove_event_tags", title="t", description="d", url_name="x", method="POST", write=True, destructive=False
    )
    with pytest.raises(AssertionError, match="destructive"):
        _assert_delete_is_gated(reversible)


def test_every_reversible_remove_tool_exists() -> None:
    assert REVERSIBLE_REMOVE_TOOLS <= {tool.name for tool in _ALL}


def test_every_delete_tool_is_in_the_expected_set() -> None:
    found = {tool.name for tool in _ALL if tool.method == "DELETE" or tool.name.startswith(DELETE_LIKE_PREFIXES)}
    assert found - REVERSIBLE_REMOVE_TOOLS == DELETE_TOOLS


def test_deletes_and_flags(subtests: pytest.Subtests) -> None:
    for tool in every_tool():
        with subtests.test(tool=tool.name):
            _op, _handler, _perms = _handler_and_permissions(tool)
            _assert_delete_is_gated(tool)
            assert tool.write == (tool.method != "GET"), f"{tool.name}: write flag does not match {tool.method}"
            if tool.method == "GET":
                assert not tool.destructive and tool.idempotent, f"{tool.name}: a read tool must be idempotent"


def test_annotations(subtests: pytest.Subtests) -> None:
    for tool in every_tool():
        with subtests.test(tool=tool.name):
            ann = tool.listing()["annotations"]
            assert ann["readOnlyHint"] == (not tool.write), f"{tool.name}: readOnlyHint"
            assert ann["destructiveHint"] == (tool.name in DESTRUCTIVE_TOOLS), f"{tool.name}: destructiveHint"
            assert ann["openWorldHint"] is False, f"{tool.name}: openWorldHint"
            if tool.name in NOTIFYING_UPDATES:
                assert ann["idempotentHint"] is False, f"{tool.name}: a retry notifies again"
            elif tool.method in {"GET", "PUT", "PATCH", "DELETE"}:
                assert ann["idempotentHint"] is True, f"{tool.name}: idempotentHint on {tool.method}"
            if tool.url_name == "update_event_status":
                assert ann["idempotentHint"] is True, f"{tool.name}: a status route is idempotent"


def test_status_tools_force_status_and_never_refund() -> None:
    status_tools = {tool.name: tool for tool in _ALL if tool.url_name == "update_event_status"}
    assert set(status_tools) == {"publish_event", "unpublish_event", "close_event", "cancel_event"}
    assert {n: tl.fixed["status"] for n, tl in status_tools.items()} == {
        "publish_event": "open",
        "unpublish_event": "draft",
        "close_event": "closed",
        "cancel_event": "cancelled",
    }
    for name, tool in status_tools.items():
        assert tool.fixed["refund_tickets"] is False, f"{name}: refund_tickets must be forced false"
        props = tool.listing()["inputSchema"]["properties"]
        assert "refund_tickets" not in props and "status" not in props, f"{name}: leaks a forced field"
    create = next(tool for tool in _ALL if tool.name == "create_event")
    assert "status" not in create.listing()["inputSchema"]["properties"]


# --- (e) confirm coverage ---------------------------------------------------------------------------------------


def test_confirm_tools_are_exactly_the_expected_set() -> None:
    actual = {tool.name for tool in _ALL if tool.confirm is not None}
    assert actual == CONFIRM_TOOLS, (
        f"unexpected: {sorted(actual - CONFIRM_TOOLS)}, missing: {sorted(CONFIRM_TOOLS - actual)}"
    )
    for tool in _ALL:
        if tool.confirm is not None:
            assert tool.write, f"{tool.name}: a confirm tool must be a write tool"
            assert "confirm" in tool.listing()["inputSchema"]["properties"], f"{tool.name}: no confirm input"


# --- (f) snapshot --------------------------------------------------------------------------------------------------


def test_tool_list_snapshot() -> None:
    actual = {tool.name: tuple(sorted(tool.listing()["inputSchema"]["properties"])) for tool in _ALL}
    assert set(actual) == set(SNAPSHOT), (
        f"tool names changed. added: {sorted(set(actual) - set(SNAPSHOT))}, "
        f"removed: {sorted(set(SNAPSHOT) - set(actual))}"
    )
    for name, props in actual.items():
        assert props == SNAPSHOT[name], f"{name}: input properties changed: {props}"


def _refs(node: t.Any) -> set[str]:
    if isinstance(node, dict):
        own = {node["$ref"]} if isinstance(node.get("$ref"), str) else set()
        return own.union(*(_refs(v) for v in node.values()))
    if isinstance(node, list):
        return set().union(*(_refs(v) for v in node))
    return set()


def test_input_schema_is_a_json_schema_object(subtests: pytest.Subtests) -> None:
    for tool in every_tool():
        with subtests.test(tool=tool.name):
            schema = tool.listing()["inputSchema"]
            assert schema["type"] == "object", f"{tool.name}: inputSchema is not an object"
            assert isinstance(schema["properties"], dict), f"{tool.name}: properties is not an object"
            assert all(isinstance(p, dict) for p in schema["properties"].values()), (
                f"{tool.name}: a property is not a schema"
            )
            refs = _refs(schema)
            assert all(r.startswith("#/$defs/") and r[8:] in schema.get("$defs", {}) for r in refs), (
                f"{tool.name}: dangling $ref"
            )
            assert set(schema.get("required", [])) <= set(schema["properties"]), (
                f"{tool.name}: required not in properties"
            )
            assert 1 <= len(tool.description) <= 600, f"{tool.name}: description length"
            assert tool.description.count(". ") <= 5, f"{tool.name}: description is too long"


@pytest.mark.parametrize("tool", [tl for tl in _ALL if tl.require_body], ids=_ids)
def test_require_body_tools_list_every_body_property_as_required(tool: Tool) -> None:
    schema = tool.listing()["inputSchema"]
    spec = tools._spec(tool.url_name, tool.method)
    removed = set(tool.fixed) | tool.hidden
    body = {k for k, where in spec.location.items() if where == "body" and k not in removed}
    assert body and body <= set(schema["required"]), f"{tool.name}: {sorted(body - set(schema.get('required', [])))}"
    assert "replaces every field" in tool.description, tool.name


def test_every_full_replace_questionnaire_tool_requires_the_body() -> None:
    names = {tl.name for tl in _ALL if tl.require_body}
    assert {
        "update_questionnaire_section",
        "update_multiple_choice_question",
        "update_multiple_choice_option",
        "update_free_text_question",
        "update_file_upload_question",
    } == names
