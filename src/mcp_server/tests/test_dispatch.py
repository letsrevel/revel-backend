"""End-to-end dispatch of the three proving tools, the auth seam, budget, throttles and logging."""

import typing as t

import pytest
import structlog
from django.core.cache import cache
from django.core.handlers.wsgi import WSGIRequest
from django.http import HttpRequest
from django.test import RequestFactory
from django.test.client import Client
from django.utils import timezone
from oauth2_provider.models import AccessToken
from pytest_django.fixtures import Settings

from accounts.models import RevelUser
from events.models import Event, Organization
from mcp_server import budget, dispatch, tools
from mcp_server.catalog.events import PUBLISH_NOTICE
from mcp_server.tests.catalog_snapshot import every_tool
from mcp_server.tests.conftest import McpClient, make_token
from oauth.models import OAuthApplication

pytestmark = pytest.mark.django_db


@pytest.fixture
def draft_event(organization: Organization) -> Event:
    return Event.objects.create(
        organization=organization, name="Draft", slug="draft", start=timezone.now(), status=Event.EventStatus.DRAFT
    )


def _rest_get(token: str, path: str) -> t.Any:
    return Client().get(path, HTTP_AUTHORIZATION=f"Bearer {token}")


# --- parity -------------------------------------------------------------------------------------------------


def test_list_my_organizations_matches_rest_minus_contact_email(
    mcp: McpClient, organization: Organization, verified_user: RevelUser, oauth_app: OAuthApplication
) -> None:
    organization.contact_email = "org@example.com"
    organization.contact_email_verified = True
    organization.contact_method = Organization.ContactMethod.EMAIL
    organization.save()
    unbound = make_token(verified_user, oauth_app, resource=[])
    rest = _rest_get(unbound, "/api/dashboard/organizations")
    assert rest.status_code == 200
    expected = rest.json()
    assert expected["results"], "fixture must produce a row"
    assert any("contact_email" in row for row in expected["results"])  # the field exists in REST...
    result = mcp.call("list_my_organizations")
    assert "isError" not in result
    structured = result["structuredContent"]
    assert all("contact_email" not in row for row in structured["results"])  # ...and is gone from MCP
    expected = tools.drop_keys(
        expected, tools.BY_NAME["list_my_organizations"].drop, tools.BY_NAME["list_my_organizations"].keep
    )
    assert structured == expected
    assert result["content"][0]["type"] == "text"


def test_arguments_reach_the_route(mcp: McpClient, organization: Organization) -> None:
    result = mcp.call("list_my_organizations", {"search": "no-such-name-anywhere"})
    assert result["structuredContent"]["count"] == 0
    result = mcp.call("list_my_organizations", {"search": "Test"})
    assert result["structuredContent"]["count"] == 1


def test_unknown_and_hidden_arguments_are_refused(mcp: McpClient) -> None:
    """MCP 2025-11-25 (SEP-1303): bad input is a tool result, not a protocol error, so the model can correct itself."""
    result = mcp.call("list_my_organizations", {"bogus": 1})
    assert result["isError"] is True
    assert "bogus" in result["structuredContent"]["detail"]
    result = mcp.call("publish_event", {"event_id": "00000000-0000-0000-0000-000000000000", "status": "closed"})
    assert result["isError"] is True
    assert "status" in result["structuredContent"]["detail"]
    result = mcp.call("list_my_organizations", {"confirm": True})
    assert result["isError"] is True


def test_route_validation_error_is_returned(mcp: McpClient) -> None:
    result = mcp.call("list_my_organizations", {"page": 0})
    assert result["isError"] is True
    assert result["structuredContent"]["status"] == 422


def test_invalid_path_value_is_a_tool_error(mcp: McpClient) -> None:
    result = mcp.call("publish_event", {"event_id": "not-a-uuid", "confirm": True})
    assert result["isError"] is True
    assert result["structuredContent"]["status"] == 422


def test_search_public_events_sends_no_authorization(
    mcp: McpClient, monkeypatch: pytest.MonkeyPatch, draft_event: Event
) -> None:
    environs: list[dict[str, t.Any]] = []
    real = WSGIRequest

    def spy(environ: dict[str, t.Any]) -> t.Any:
        environs.append(dict(environ))
        return real(environ)

    monkeypatch.setattr(dispatch, "WSGIRequest", spy)
    mcp.client.cookies["sessionid"] = "abc"
    result = mcp.call("search_public_events")
    assert "isError" not in result
    assert len(environs) == 1
    assert "HTTP_AUTHORIZATION" not in environs[0]
    assert "HTTP_COOKIE" not in environs[0]
    anonymous = Client().get("/api/events/").json()
    for row in anonymous["results"]:
        row.pop("contact_email", None)
    assert result["structuredContent"]["count"] == anonymous["count"]


def test_authenticated_tools_do_send_the_bearer(mcp: McpClient, monkeypatch: pytest.MonkeyPatch) -> None:
    environs: list[dict[str, t.Any]] = []
    real = WSGIRequest

    def spy(environ: dict[str, t.Any]) -> t.Any:
        environs.append(dict(environ))
        return real(environ)

    monkeypatch.setattr(dispatch, "WSGIRequest", spy)
    mcp.client.cookies["sessionid"] = "abc"
    mcp.call("list_my_organizations")
    assert "HTTP_COOKIE" not in environs[0]
    assert environs[0]["HTTP_AUTHORIZATION"].startswith("Bearer ")
    assert environs[0]["REQUEST_METHOD"] == "GET"
    assert environs[0]["PATH_INFO"] == "/api/dashboard/organizations"
    assert environs[0]["SCRIPT_NAME"] == ""


# --- confirm gate -------------------------------------------------------------------------------------------


def test_publish_without_confirm_is_a_preview(mcp: McpClient, draft_event: Event) -> None:
    result = mcp.call("publish_event", {"event_id": str(draft_event.id)})
    assert "isError" not in result
    out = result["structuredContent"]
    assert out["preview"] is True
    assert out["will_happen"] == PUBLISH_NOTICE
    assert out["tool"] == "publish_event"
    assert out["arguments"] == {"event_id": str(draft_event.id)}
    assert "confirm=true" in out["next"]
    draft_event.refresh_from_db()
    assert draft_event.status == Event.EventStatus.DRAFT


def test_publish_with_confirm_false_is_still_a_preview(mcp: McpClient, draft_event: Event) -> None:
    result = mcp.call("publish_event", {"event_id": str(draft_event.id), "confirm": False})
    assert result["structuredContent"]["preview"] is True
    draft_event.refresh_from_db()
    assert draft_event.status == Event.EventStatus.DRAFT


def test_publish_with_confirm_opens_the_event(mcp: McpClient, draft_event: Event) -> None:
    Organization.objects.filter(pk=draft_event.organization_id).update(visibility="public")  # live events need it
    result = mcp.call("publish_event", {"event_id": str(draft_event.id), "confirm": True})
    assert "isError" not in result, result
    out = result["structuredContent"]
    assert out["did"] == PUBLISH_NOTICE
    assert out["status"] == "open"
    assert "contact_email" not in str(out)
    draft_event.refresh_from_db()
    assert draft_event.status == Event.EventStatus.OPEN


def test_missing_scope_is_a_403_tool_error(
    verified_user: RevelUser, oauth_app: OAuthApplication, draft_event: Event
) -> None:
    client = McpClient(make_token(verified_user, oauth_app, "org:read"))
    result = client.call("publish_event", {"event_id": str(draft_event.id), "confirm": True})
    assert result["isError"] is True
    assert result["structuredContent"]["status"] == 403
    draft_event.refresh_from_db()
    assert draft_event.status == Event.EventStatus.DRAFT


def test_route_failure_is_a_tool_error(mcp: McpClient, draft_event: Event) -> None:
    result = mcp.call("publish_event", {"event_id": "00000000-0000-0000-0000-000000000000", "confirm": True})
    assert result["isError"] is True
    assert result["structuredContent"]["status"] in {403, 404}


def test_write_tools_switch(settings: Settings, mcp: McpClient, draft_event: Event) -> None:
    settings.MCP_WRITE_TOOLS = False
    names = {tool["name"] for tool in mcp.rpc("tools/list")["result"]["tools"]}
    assert names == {tool.name for tool in tools.TOOLS if not tool.write}
    body = mcp.rpc("tools/call", {"name": "publish_event", "arguments": {"event_id": str(draft_event.id)}})
    assert body["error"]["code"] == -32602
    draft_event.refresh_from_db()
    assert draft_event.status == Event.EventStatus.DRAFT


# --- tool table consistency ---------------------------------------------------------------------------------


def test_tool_method_agrees_with_ninja(subtests: pytest.Subtests) -> None:
    for tool in every_tool():
        with subtests.test(tool=tool.name):
            assert dispatch.route_methods(tool.url_name) >= {tool.method}


def test_schemas_are_generated(subtests: pytest.Subtests) -> None:
    for tool in every_tool():
        with subtests.test(tool=tool.name):
            schema = tool.listing()["inputSchema"]
            assert "#/components" not in str(schema)
            for name in tool.fixed:
                assert name not in schema["properties"]
            if not tool.write:
                assert tools.output_schema(tool), f"{tool.name}: a read tool needs a response schema"


# --- auth seam ----------------------------------------------------------------------------------------------


def test_mcp_bound_token_is_refused_on_the_real_api_but_works_through_mcp(mcp: McpClient, token: str) -> None:
    assert _rest_get(token, "/api/dashboard/organizations").status_code == 401
    assert mcp.call("list_my_organizations")["structuredContent"]["count"] >= 0


def test_marker_cannot_come_from_the_request(token: str) -> None:
    client = Client()
    bearer: dict[str, t.Any] = {"HTTP_AUTHORIZATION": f"Bearer {token}"}
    extras: tuple[dict[str, t.Any], ...] = (
        {"HTTP__MCP_DISPATCH_TOKEN": token},
        {"_mcp_dispatch_token": token},
        {"HTTP_X_MCP_DISPATCH_TOKEN": "1"},
    )
    for extra in extras:
        response = client.get("/api/dashboard/organizations", **bearer, **extra)
        assert response.status_code == 401
    response = client.get(f"/api/dashboard/organizations?_mcp_dispatch_token={token}", **bearer)
    assert response.status_code == 401
    response = client.post(
        "/api/dashboard/organizations",
        data={"_mcp_dispatch_token": token},
        **bearer,
    )
    assert response.status_code in {401, 405}


def _outer(token: str) -> HttpRequest:
    """A stand-in for the real ``/mcp`` request after DOT verified ``token``."""
    outer = RequestFactory().post("/mcp", HTTP_AUTHORIZATION=f"Bearer {token}")
    import hashlib

    outer._oauth_access_token = AccessToken.objects.get(  # type: ignore[attr-defined]
        token_checksum=hashlib.sha256(token.encode()).hexdigest()
    )
    return outer


def _via_seam(token: str) -> int:
    return dispatch.dispatch(
        _outer(token),
        url_name="dashboard_organizations",
        method="GET",
        path_kwargs={},
        query={},
        body=None,
        anonymous=False,
    ).status


def test_seam_accepts_a_good_token(token: str) -> None:
    assert _via_seam(token) == 200


def test_seam_refuses_an_inactive_user(token: str, verified_user: RevelUser) -> None:
    verified_user.is_active = False
    verified_user.save(update_fields=["is_active"])
    assert _via_seam(token) == 401


def test_seam_refuses_a_deactivated_app(token: str, oauth_app: OAuthApplication) -> None:
    oauth_app.is_active = False
    oauth_app.save(update_fields=["is_active"])
    assert _via_seam(token) == 401


def test_seam_refuses_an_unverified_user(token: str, verified_user: RevelUser) -> None:
    verified_user.email_verified = False
    verified_user.save(update_fields=["email_verified"])
    assert _via_seam(token) == 401


def test_seam_refuses_an_expired_token(token: str) -> None:
    outer = _outer(token)
    AccessToken.objects.filter(pk=outer._oauth_access_token.pk).update(expires=timezone.now())  # type: ignore[attr-defined]
    outer._oauth_access_token.refresh_from_db()  # type: ignore[attr-defined]
    result = dispatch.dispatch(
        outer, url_name="dashboard_organizations", method="GET", path_kwargs={}, query={}, body=None, anonymous=False
    )
    assert result.status == 401


def test_seam_needs_the_marker_token_to_match_the_bearer(
    token: str, verified_user: RevelUser, oauth_app: OAuthApplication
) -> None:
    other = make_token(verified_user, oauth_app)
    outer = _outer(token)
    outer.META["HTTP_AUTHORIZATION"] = f"Bearer {other}"
    # The marker holds ``token``'s row but the sub-request carries ``other``: not the same bearer, so DOT runs
    # and refuses ``other`` (bound to /mcp) on /api.
    result = dispatch.dispatch(
        outer, url_name="dashboard_organizations", method="GET", path_kwargs={}, query={}, body=None, anonymous=False
    )
    assert result.status == 401


def test_dot_is_not_called_on_the_seam(token: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from common import authentication

    class Refuse:
        def __call__(self) -> t.Any:
            raise AssertionError("verify_request must be skipped")

        def cache_clear(self) -> None:  # the settings-change receiver calls it on teardown
            pass

    monkeypatch.setattr(authentication, "_oauthlib_core", Refuse())
    assert _via_seam(token) == 200


def test_scopes_still_enforced_through_the_seam(verified_user: RevelUser, oauth_app: OAuthApplication) -> None:
    weak = make_token(verified_user, oauth_app, "me:read")
    assert _via_seam(weak) == 403


# --- budget -------------------------------------------------------------------------------------------------


def test_fit_leaves_small_results_alone() -> None:
    small = {"id": "1", "text": "x"}
    assert budget.fit(small) is small


def test_fit_cuts_long_text_and_keeps_identifiers() -> None:
    big = {"id": "i" * 5_000, "slug": "s" * 500, "items": [{"description": "d" * 30_000} for _ in range(3)]}
    out = budget.fit(big)
    assert out["output_truncated"] is True
    assert "page_size" in out["truncation_hint"]
    assert out["id"] == big["id"]
    assert out["slug"] == big["slug"]
    assert all(len(item["description"]) < 30_000 for item in out["items"])


def test_fit_flags_too_many_items() -> None:
    out = budget.fit({"items": [{"name": "n" * 100} for _ in range(2_000)]})
    assert out["output_truncated"] is True
    assert out["truncation_hint"] == budget.OVER
    assert budget._size(out) <= budget.MAX_CHARS
    assert 0 < len(out["items"]) < 2_000


def test_fit_shortens_nested_lists_and_keeps_ids() -> None:
    seats = [{"id": f"{i:08x}-0000-4000-8000-{i:012x}", "label": f"A{i}"} for i in range(2_000)]
    out = budget.fit({"id": "x", "seats": seats})
    assert budget._size(out) <= budget.MAX_CHARS
    assert out["id"] == "x"
    assert 0 < len(out["seats"]) < 2_000
    assert out["truncation_hint"] == budget.OVER


def test_fit_falls_back_to_keep_scalars(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(budget, "MAX_CHARS", 300)
    wide = {f"field_{i}_{'k' * 30}": i for i in range(50)}
    out = budget.fit({"id": "x", "count": 3, "items": [wide, wide], "other": "o" * 10})
    assert out == {"id": "x", "count": 3, "output_truncated": True, "truncation_hint": budget.OVER}


def test_oversize_tool_result_is_truncated(mcp: McpClient, monkeypatch: pytest.MonkeyPatch) -> None:
    huge = dispatch.DispatchResult(200, {"count": 1, "results": [{"id": "x", "name": "n" * 60_000}]})
    monkeypatch.setattr(tools, "dispatch", lambda *a, **k: huge)
    result = mcp.call("list_my_organizations")
    out = result["structuredContent"]
    assert out["output_truncated"] is True
    assert out["results"][0]["id"] == "x"
    assert len(result["content"][0]["text"]) <= budget.MAX_CHARS + 2000


# --- throttles ----------------------------------------------------------------------------------------------


def test_ip_throttle_429(monkeypatch: pytest.MonkeyPatch, mcp: McpClient) -> None:
    from common.throttling import McpIPThrottle

    monkeypatch.setattr(McpIPThrottle, "rate", "2/min")
    monkeypatch.setattr(McpIPThrottle, "num_requests", 2, raising=False)
    cache.clear()
    codes = [mcp.raw({"jsonrpc": "2.0", "id": 1, "method": "ping"}).status_code for _ in range(4)]
    assert codes[:2] == [200, 200]
    assert codes[-1] == 429
    response = mcp.raw({"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert response.status_code == 429
    assert int(response["Retry-After"]) >= 1


def test_ip_throttle_runs_before_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    from common.throttling import McpIPThrottle

    monkeypatch.setattr(McpIPThrottle, "num_requests", 1, raising=False)
    monkeypatch.setattr(McpIPThrottle, "rate", "1/min")
    cache.clear()
    anonymous = McpClient(None)
    assert anonymous.raw({}).status_code == 401
    assert anonymous.raw({}).status_code == 429


def test_user_throttle_429_only_on_tool_calls(monkeypatch: pytest.MonkeyPatch, mcp: McpClient) -> None:
    from common.throttling import McpUserThrottle

    monkeypatch.setattr(McpUserThrottle, "rate", "2/min")
    monkeypatch.setattr(McpUserThrottle, "num_requests", 2, raising=False)
    cache.clear()
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "list_my_organizations"}}
    assert [mcp.raw(call).status_code for _ in range(2)] == [200, 200]
    response = mcp.raw(call)
    assert response.status_code == 429
    assert "Retry-After" in response
    assert mcp.raw({"jsonrpc": "2.0", "id": 2, "method": "ping"}).status_code == 200


# --- logging ------------------------------------------------------------------------------------------------


def test_tool_call_is_logged_without_arguments_or_results(
    mcp: McpClient, organization: Organization, oauth_app: OAuthApplication, verified_user: RevelUser
) -> None:
    secret = "needle-in-arguments"
    with structlog.testing.capture_logs() as logs:
        mcp.call("list_my_organizations", {"search": secret})
    events = [entry for entry in logs if entry["event"] == "mcp_tool_call"]
    assert len(events) == 1
    entry = events[0]
    assert entry["tool"] == "list_my_organizations"
    assert entry["client_id"] == oauth_app.client_id
    assert entry["user_id"] == str(verified_user.pk)
    assert entry["status"] == 200
    assert entry["is_error"] is False
    assert entry["preview"] is False
    assert isinstance(entry["duration_ms"], int)
    assert secret not in str(logs)
    assert organization.name not in str(logs)


def test_failed_tool_call_is_still_audited(mcp: McpClient, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*args: t.Any, **kwargs: t.Any) -> t.Any:
        raise RuntimeError("route exploded")

    monkeypatch.setattr(tools, "execute", boom)
    with structlog.testing.capture_logs() as logs:
        body = mcp.rpc("tools/call", {"name": "list_my_organizations", "arguments": {}})
    assert body["error"]["code"] == -32603
    entries = [entry for entry in logs if entry["event"] == "mcp_tool_call"]
    assert len(entries) == 1
    assert entries[0]["tool"] == "list_my_organizations"
    assert entries[0]["is_error"] is True and entries[0]["status"] is None
    assert entries[0]["user_id"] and entries[0]["client_id"]


def test_non_json_route_body_is_not_echoed() -> None:
    from django.http import HttpResponse

    response = HttpResponse("<html>secret stack trace</html>", status=500)
    with structlog.testing.capture_logs() as logs:
        parsed = dispatch._parse(response)
    assert parsed == {"detail": "The route returned a non-JSON response."}
    warning = next(entry for entry in logs if entry["event"] == "mcp_non_json_route_response")
    assert warning["log_level"] == "warning" and warning["status"] == 500
    assert warning["body_length"] == len(response.content)
    assert "secret stack trace" not in str(parsed)
    assert "secret stack trace" not in str(logs)


def test_dispatch_does_not_resolve_the_location_when_the_route_ignores_it(
    mcp: McpClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``outer.user_location or ...`` called ``__bool__``, which runs the GeoIP lookup for every tool call."""
    lookups: list[str] = []
    monkeypatch.setattr("geo.ip2.resolve_ip_to_point", lambda ip: lookups.append(ip))
    result = mcp.call("list_my_organizations")
    assert "isError" not in result
    assert lookups == []


# --- conditional headers (If-Match) -------------------------------------------------------------------------


def _environ(outer: HttpRequest, headers: t.Mapping[str, str] | None = None) -> dict[str, t.Any]:
    return dispatch._build_environ(
        outer, method="PUT", path="/x", query="", body=b"{}", anonymous=False, headers=headers
    )


def test_outer_conditional_headers_are_not_forwarded() -> None:
    outer = RequestFactory().put("/mcp", HTTP_IF_MATCH='"1"', HTTP_IF_NONE_MATCH='"2"', HTTP_X_KEEP="y")
    environ = _environ(outer)
    assert "HTTP_IF_MATCH" not in environ
    assert "HTTP_IF_NONE_MATCH" not in environ
    assert environ["HTTP_X_KEEP"] == "y"


def test_headers_argument_reaches_the_sub_request_and_beats_the_outer_one() -> None:
    outer = RequestFactory().put("/mcp", HTTP_IF_MATCH='"outer"')
    environ = _environ(outer, {"If-Match": '"mine"'})
    assert environ["HTTP_IF_MATCH"] == '"mine"'


def test_edit_event_exposes_version_as_a_header_argument() -> None:
    """``edit_event`` declares the ``If-Match`` header parameter, so the tool exposes ``version``."""
    spec = tools._spec("edit_event", "PUT")
    assert spec.location["version"] == "header"
    assert "version" not in spec.required


def test_fit_keeps_version_when_only_scalar_fields_survive() -> None:
    """A result that does not fit even with one item per list keeps ``version`` for ``If-Match`` (#1777)."""
    big = {"id": "e", "version": "1733700000123456", "venue": {"metadata": {f"k{i}": i for i in range(6_000)}}}
    out = budget.fit(big)
    assert out["output_truncated"] is True
    assert "venue" not in out
    assert out["version"] == "1733700000123456"


def test_fit_still_cuts_a_nested_version_string() -> None:
    """Only the top-level ``version`` is protected: a ``version`` key in free-form metadata is cut like any text."""
    sectors = [{"name": f"s{i}", "metadata": {"version": "v" * 15_000}} for i in range(3)]
    out = budget.fit({"id": "venue", "sectors": sectors})
    assert out["output_truncated"] is True
    assert len(out["sectors"]) == 3
    assert all(len(s["metadata"]["version"]) < 15_000 for s in out["sectors"])
