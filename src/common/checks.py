"""Deploy-time validation of the instance's public URLs and sender domain (#1039).

Registered from ``CommonConfig.ready()``. Everything is skipped under ``DEBUG``. A local or
empty ``BASE_URL`` is an Error, so a production instance fails ``manage.py check`` (and
therefore ``migrate`` in the web entrypoint) instead of emailing links — including
``List-Unsubscribe`` one-click URLs — that point at a host which isn't this API.
The rest are Warnings: they degrade links or deliverability but don't strand users.
No DB access, so the checks run before migrations.
"""

import ipaddress
import re
import typing as t
from urllib.parse import urlsplit

from django.conf import settings
from django.core.checks import CheckMessage, Error, Warning, register

from common.utils import apex_email_domain

BASE_URL_LOCAL_CHECK_ID = "common.E001"
BASE_URL_HTTPS_CHECK_ID = "common.W002"
FRONTEND_BASE_URL_LOCAL_CHECK_ID = "common.W003"
FOREIGN_SENDER_DOMAIN_CHECK_ID = "common.W004"
CUSTOM_DOMAIN_URL_TEMPLATE_INVALID_CHECK_ID = "common.E002"
CUSTOM_DOMAIN_URL_TEMPLATE_HTTPS_CHECK_ID = "common.W005"
UNSUBSCRIBE_KEYS_CHECK_ID = "common.W006"
SALT_COMMA_CHECK_ID = "common.W007"
CUSTOM_DOMAIN_SSO_SAME_SITE_CHECK_ID = "common.W008"

# One DNS label (letters, digits, inner hyphens), for validating PLATFORM_APEX_DOMAINS entries.
_APEX_LABEL_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")

# Hostnames used to probe CUSTOM_DOMAIN_URL_TEMPLATE. Two of them, so a template whose fixed host happens to equal
# one probe still fails: the host must follow the placeholder.
_TEMPLATE_PROBE_HOST = "probe-host.example"
_TEMPLATE_PROBE_HOST_ALT = "other-probe.example"

# The old BASE_URL default: the demo *frontend* host, never a valid API origin (#1039).
_OLD_DEFAULT_HOST = "demo.letsrevel.io"
_PROJECT_DOMAIN = "letsrevel.io"


def _host(url: str) -> str:
    return (urlsplit(url.strip()).hostname or "").lower()


def _is_local(host: str) -> bool:
    """Empty, ``localhost`` or any loopback IP literal (all of 127.0.0.0/8 and ::1)."""
    if not host or host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _on_project_domain(host: str) -> bool:
    return host == _PROJECT_DOMAIN or host.endswith(f".{_PROJECT_DOMAIN}")


@register()
def check_deploy_urls(app_configs: t.Any, **kwargs: t.Any) -> list[CheckMessage]:
    """Production instances must advertise their own public origins.

    Args:
        app_configs: Django's app filter (unused; the check is global).
        **kwargs: Django's check kwargs (unused).

    Returns:
        The problems found; nothing while ``DEBUG`` is on.
    """
    if settings.DEBUG:
        return []
    messages: list[CheckMessage] = []
    base_url = str(settings.BASE_URL or "")
    base_host = _host(base_url)

    if _is_local(base_host) or base_host == _OLD_DEFAULT_HOST:
        if base_host == _OLD_DEFAULT_HOST:
            problem = "is the old default (the demo frontend host), not this instance's API"
        elif base_url.strip() and not urlsplit(base_url.strip()).scheme:
            problem = "is not an absolute URL (it needs a scheme such as https://)"
        else:
            problem = "is not a public address"
        messages.append(
            Error(
                f"BASE_URL is {base_url!r}, which {problem}, while DEBUG is off.",
                hint=(
                    "Set BASE_URL to this API's public HTTPS origin (e.g. https://api.example.org). "
                    "It builds absolute backend links in emails, including List-Unsubscribe."
                ),
                id=BASE_URL_LOCAL_CHECK_ID,
            )
        )
    elif urlsplit(base_url.strip()).scheme != "https":
        messages.append(
            Warning(
                f"BASE_URL {base_url!r} does not use https.",
                hint="Mail providers only honour HTTPS one-click unsubscribe links; use an https:// origin.",
                id=BASE_URL_HTTPS_CHECK_ID,
            )
        )

    if _is_local(_host(str(settings.FRONTEND_BASE_URL or ""))):
        messages.append(
            Warning(
                f"FRONTEND_BASE_URL {settings.FRONTEND_BASE_URL!r} is not a public origin while DEBUG is off.",
                hint=(
                    "Set FRONTEND_BASE_URL to the web app's public origin. Also check "
                    "SiteSettings.frontend_base_url in the admin: it is seeded once from this setting "
                    "and email links use it."
                ),
                id=FRONTEND_BASE_URL_LOCAL_CHECK_ID,
            )
        )

    if (
        not _is_local(base_host)
        and base_host != _OLD_DEFAULT_HOST
        and _on_project_domain(apex_email_domain())
        and not _on_project_domain(base_host)
    ):
        messages.append(
            Warning(
                f"DEFAULT_FROM_EMAIL sends as {_PROJECT_DOMAIN}, but this instance runs at {base_host}.",
                hint=(
                    "Set DEFAULT_FROM_EMAIL to an address on a domain you control and have authenticated "
                    "(SPF/DKIM) with your email provider."
                ),
                id=FOREIGN_SENDER_DOMAIN_CHECK_ID,
            )
        )
    return messages


@register()
def check_custom_domain_url_template(app_configs: t.Any, **kwargs: t.Any) -> list[CheckMessage]:
    """``CUSTOM_DOMAIN_URL_TEMPLATE`` must build a real origin from a hostname (#1153).

    A template without ``{hostname}`` collapses every tenant onto one origin, one with stray
    braces raises while links are built (breaking notification rendering), a non-http(s)
    one yields unusable links, and one whose host part does not carry the hostname (for
    example ``https://{hostname}.evil.com`` or ``https://evil.com/{hostname}``) sends tenant
    links to a foreign host. All are Errors, and they apply under ``DEBUG`` too since the
    template is wrong anywhere. A plain-http template outside ``DEBUG`` is a Warning.

    Args:
        app_configs: Django's app filter (unused; the check is global).
        **kwargs: Django's check kwargs (unused).

    Returns:
        The problems found.
    """
    template = str(settings.CUSTOM_DOMAIN_URL_TEMPLATE or "").strip()
    problem: str | None = None
    if "{hostname}" not in template:
        problem = "does not contain the {hostname} placeholder"
    else:
        try:
            origin = template.format(hostname=_TEMPLATE_PROBE_HOST)
        except KeyError, IndexError, ValueError:
            problem = "is not a valid format string (stray braces or placeholders other than {hostname})"
        else:
            if urlsplit(origin).scheme not in ("http", "https") or not _host(origin):
                problem = "does not start with http:// or https://"
            elif (
                _host(origin) != _TEMPLATE_PROBE_HOST
                or _host(template.format(hostname=_TEMPLATE_PROBE_HOST_ALT)) != _TEMPLATE_PROBE_HOST_ALT
            ):
                problem = "does not put {hostname} in the host part"
    if problem:
        return [
            Error(
                f"CUSTOM_DOMAIN_URL_TEMPLATE {settings.CUSTOM_DOMAIN_URL_TEMPLATE!r} {problem}.",
                hint="Use an origin with the hostname placeholder, e.g. https://{hostname}.",
                id=CUSTOM_DOMAIN_URL_TEMPLATE_INVALID_CHECK_ID,
            )
        ]
    if not settings.DEBUG and urlsplit(template.format(hostname=_TEMPLATE_PROBE_HOST)).scheme != "https":
        return [
            Warning(
                f"CUSTOM_DOMAIN_URL_TEMPLATE {settings.CUSTOM_DOMAIN_URL_TEMPLATE!r} does not use https.",
                hint="Tenant links in emails should be HTTPS; use https://{hostname}.",
                id=CUSTOM_DOMAIN_URL_TEMPLATE_HTTPS_CHECK_ID,
            )
        ]
    return []


def _idna(host: str) -> str:
    """``host`` in IDNA (punycode) form, as ``events.utils.hostname.normalize_hostname`` does; unchanged if invalid."""
    try:
        return host.encode("idna").decode("ascii")
    except UnicodeError:
        return host


def _registrable_domain(host: str) -> str:
    """Return the registrable domain of ``host``.

    A ``PLATFORM_APEX_DOMAINS`` entry that equals the host or is a parent of it wins (longest match).

    Args:
        host: A lowercase hostname.

    Returns:
        The configured apex, or the last two labels of ``host``.
    """
    # Same rule as ``events.utils.hostname.platform_hosts``: malformed entries (a bare suffix such as ``com``,
    # empty or bad labels) are ignored, so they cannot make two different sites look the same.
    apexes = sorted(
        (
            apex
            for entry in settings.PLATFORM_APEX_DOMAINS
            if (apex := _idna(str(entry).strip().lower().rstrip("."))).count(".") >= 1
            and all(map(_APEX_LABEL_RE.fullmatch, apex.split(".")))
        ),
        key=len,
        reverse=True,
    )
    for apex in apexes:
        if host == apex or host.endswith(f".{apex}"):
            return apex
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return host  # an IP literal is its own site: never split it into labels
    # ponytail: naive last-two-labels rule, wrong under multi-part public suffixes (a.co.uk gives co.uk).
    # Operators set PLATFORM_APEX_DOMAINS for those. Upgrade path: a public suffix list (e.g. tldextract).
    return ".".join(host.split(".")[-2:])


@register()
def check_custom_domain_sso_same_site(app_configs: t.Any, **kwargs: t.Any) -> list[CheckMessage]:
    """Warn when SSO runs on custom domains but the frontend and API are not same-site (#1896).

    With custom domains on, the confirm step after the provider sign-in relies on a SameSite=Lax
    cookie. That cookie is only sent when the frontend and the API share a scheme and a registrable
    domain. Otherwise the confirm step answers 401. A Warning, so it never blocks a deploy.

    Args:
        app_configs: Django's app filter (unused; the check is global).
        **kwargs: Django's check kwargs (unused).

    Returns:
        A Warning when OIDC SSO is configured, custom domains are on (``CUSTOM_DOMAIN_CNAME_TARGET``
        is set), not under ``DEBUG``, and ``FRONTEND_BASE_URL`` and ``BASE_URL`` are not same-site.
    """
    if settings.DEBUG or not settings.OIDC_PROVIDERS or not settings.CUSTOM_DOMAIN_CNAME_TARGET:
        return []
    frontend_url = str(settings.FRONTEND_BASE_URL or "").strip()
    api_url = str(settings.BASE_URL or "").strip()
    # A trailing dot (fully qualified form) names the same site; drop it so it cannot collapse labels.
    frontend_host = _idna(_host(frontend_url).rstrip("."))
    api_host = _idna(_host(api_url).rstrip("."))
    if not frontend_host or not api_host:
        return []  # check_deploy_urls already reports bad URLs
    same_site = urlsplit(frontend_url).scheme.lower() == urlsplit(api_url).scheme.lower() and _registrable_domain(
        frontend_host
    ) == _registrable_domain(api_host)
    if same_site:
        return []
    return [
        Warning(
            f"FRONTEND_BASE_URL {settings.FRONTEND_BASE_URL!r} and BASE_URL {settings.BASE_URL!r} "
            "are not on the same site.",
            hint=(
                "Single sign-on on custom domains needs the platform frontend and the API on the same registrable "
                "domain and scheme (e.g. https://example.org and https://api.example.org): the confirm step after "
                "the provider sign-in relies on a SameSite=Lax cookie and answers 401 otherwise. Also check "
                "SiteSettings.frontend_base_url in the admin: the confirm page uses it, and this check cannot read it."
            ),
            id=CUSTOM_DOMAIN_SSO_SAME_SITE_CHECK_ID,
        )
    ]


@register()
def check_secret_key_rotation(app_configs: t.Any, **kwargs: t.Any) -> list[CheckMessage]:
    """Warn when SECRET_KEY is being rotated but unsubscribe links still depend on it.

    Unsubscribe links sit in mailboxes for years, far beyond any fallback window.

    Args:
        app_configs: Django's app filter (unused; the check is global).
        **kwargs: Django's check kwargs (unused).

    Returns:
        A Warning while ``SECRET_KEY_FALLBACKS`` is set without ``UNSUBSCRIBE_SIGNING_KEYS``.
    """
    if settings.SECRET_KEY_FALLBACKS and not settings.UNSUBSCRIBE_SIGNING_KEYS:
        return [
            Warning(
                "SECRET_KEY is being rotated but unsubscribe tokens still depend on it.",
                hint=(
                    "Set UNSUBSCRIBE_SIGNING_KEYS (new key first, the pre-rotation SECRET_KEY after it) "
                    "before dropping SECRET_KEY_FALLBACKS, or links already in mailboxes will break."
                ),
                id=UNSUBSCRIBE_KEYS_CHECK_ID,
            )
        ]
    return []


@register()
def check_salt_key_comma(app_configs: t.Any, **kwargs: t.Any) -> list[CheckMessage]:
    """Warn when the primary salt contains a comma.

    ``SALT_KEY`` is read verbatim, but ``SALT_KEY_FALLBACKS`` is comma-separated, so such a salt
    could not be listed there once it is rotated out. A Warning, so it never blocks a deploy.

    Args:
        app_configs: Django's app filter (unused; the check is global).
        **kwargs: Django's check kwargs (unused).

    Returns:
        A Warning when ``SALT_KEY[0]`` contains a comma.
    """
    if "," in str(settings.SALT_KEY[0]):
        return [
            Warning(
                "SALT_KEY contains a comma; SALT_KEY_FALLBACKS is comma-separated, so this salt cannot be "
                "rotated safely through it.",
                hint="Re-encrypt under a comma-free salt first.",
                id=SALT_COMMA_CHECK_ID,
            )
        ]
    return []
