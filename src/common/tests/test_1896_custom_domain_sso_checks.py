"""System check for SSO on custom domains: frontend and API must be same-site (#1896)."""

import typing as t

import pytest
from django.core.checks import WARNING, registry
from django.test import override_settings

from common import checks

_ONE_PROVIDER: tuple[t.Any, ...] = (object(),)

BASE: dict[str, t.Any] = {
    "DEBUG": False,
    "OIDC_PROVIDERS": _ONE_PROVIDER,
    "CUSTOM_DOMAIN_CNAME_TARGET": "customers.example.org",
    "PLATFORM_APEX_DOMAINS": (),
    "FRONTEND_BASE_URL": "https://app.example.com",
    "BASE_URL": "https://api.example.com",
}


def _messages(**overrides: t.Any) -> list[t.Any]:
    with override_settings(**{**BASE, **overrides}):
        return checks.check_custom_domain_sso_same_site(app_configs=None)


@pytest.mark.parametrize(
    ("frontend", "api"),
    [
        ("https://app.example.com", "https://api.example.com"),
        ("https://example.org", "https://api.example.org"),
        ("https://events.example.org", "https://api.example.org"),
    ],
)
def test_same_site_is_silent(frontend: str, api: str) -> None:
    assert _messages(FRONTEND_BASE_URL=frontend, BASE_URL=api) == []


@pytest.mark.parametrize(
    ("frontend", "api"),
    [
        ("https://app.example.com", "https://api.other.com"),  # different registrable domain
        ("https://app.example.com", "http://api.example.com"),  # different scheme
    ],
)
def test_not_same_site_is_a_warning(frontend: str, api: str) -> None:
    messages = _messages(FRONTEND_BASE_URL=frontend, BASE_URL=api)

    assert [m.id for m in messages] == ["common.W008"]
    assert messages[0].level == WARNING
    assert "not on the same site" in messages[0].msg
    assert "SameSite=Lax" in (messages[0].hint or "")


@pytest.mark.parametrize("bad", ["com", "", "  ", "-bad-.com", "a..com"])
def test_malformed_apex_entries_are_ignored(bad: str) -> None:
    """A malformed entry (e.g. a bare public suffix) must not make two different sites look the same."""
    messages = _messages(
        PLATFORM_APEX_DOMAINS=(bad,), FRONTEND_BASE_URL="https://app.example.com", BASE_URL="https://api.other.com"
    )
    assert [m.id for m in messages] == [checks.CUSTOM_DOMAIN_SSO_SAME_SITE_CHECK_ID]


@pytest.mark.parametrize("apex", ["exämple.co.uk", "xn--exmple-cua.co.uk"])
def test_internationalized_apex_is_kept(apex: str) -> None:
    """A Unicode or punycode apex entry matches the host in either form (IDNA), like the platform-host rule."""
    assert (
        _messages(
            PLATFORM_APEX_DOMAINS=(apex,),
            FRONTEND_BASE_URL="https://app.exämple.co.uk",
            BASE_URL="https://api.xn--exmple-cua.co.uk",
        )
        == []
    )
    messages = _messages(
        PLATFORM_APEX_DOMAINS=(apex,), FRONTEND_BASE_URL="https://app.exämple.co.uk", BASE_URL="https://api.other.co.uk"
    )
    assert [m.id for m in messages] == [checks.CUSTOM_DOMAIN_SSO_SAME_SITE_CHECK_ID]


@pytest.mark.parametrize(
    ("frontend", "api"),
    [
        ("https://192.168.1.5", "https://10.0.1.5"),  # IP literals are compared whole, not by their last two parts
        ("https://app.one.com.", "https://api.two.com."),  # a trailing dot must not collapse the sites onto "com."
    ],
)
def test_distinct_sites_in_edge_forms_warn(frontend: str, api: str) -> None:
    assert [m.id for m in _messages(FRONTEND_BASE_URL=frontend, BASE_URL=api)] == [
        checks.CUSTOM_DOMAIN_SSO_SAME_SITE_CHECK_ID
    ]


@pytest.mark.parametrize(
    ("frontend", "api"),
    [("https://10.0.1.5", "https://10.0.1.5:8443"), ("https://app.example.com.", "https://api.example.com")],
)
def test_same_site_in_edge_forms_is_silent(frontend: str, api: str) -> None:
    assert _messages(FRONTEND_BASE_URL=frontend, BASE_URL=api) == []


def test_configured_apex_makes_co_uk_subdomains_same_site() -> None:
    assert (
        _messages(
            PLATFORM_APEX_DOMAINS=("example.co.uk",),
            FRONTEND_BASE_URL="https://a.example.co.uk",
            BASE_URL="https://b.example.co.uk",
        )
        == []
    )


@pytest.mark.parametrize(
    "overrides",
    [
        {"DEBUG": True},
        {"OIDC_PROVIDERS": ()},
        {"CUSTOM_DOMAIN_CNAME_TARGET": ""},
    ],
)
def test_silent_when_sso_or_custom_domains_are_off(overrides: dict[str, t.Any]) -> None:
    assert _messages(FRONTEND_BASE_URL="https://app.example.com", BASE_URL="https://api.other.com", **overrides) == []


def test_empty_host_is_left_to_deploy_url_checks() -> None:
    assert _messages(BASE_URL="") == []


def test_check_is_registered() -> None:
    assert checks.check_custom_domain_sso_same_site in registry.registry.get_checks(include_deployment_checks=False)
