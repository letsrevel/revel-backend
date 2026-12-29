"""Builders shared by the catalog modules.

A tool maps to one REST route. The builders set the MCP annotations from the HTTP method, and a drop list that
removes person and financial-identity fields from every result (hard rule 1).
"""

import typing as t
from collections.abc import Callable

from mcp_server.tool import Tool

#: Fields removed at any depth from every tool result. The organization contact mailbox may be a person's, and
#: the Stripe and billing identity fields name the legal person behind an organization. An assistant needs none.
COMMON_DROP: frozenset[str] = frozenset(
    {
        "day_member_notice",  # who confirmed a notice in Revel: no use for a tool (#2072)
        "contact_email",
        "contact_email_verified",
        "telegram_url",
        "billing_email",
        "billing_name",
        "billing_address",
        "billing_vat_id",
        "stripe_account_email",
        "stripe_account_id",
        "created_by_name",
        "vat_id",
        "vat_id_validated",
        "vat_id_validated_at",
    }
)

#: Key prefixes removed at any depth from every tool result, in addition to ``COMMON_DROP``: the organization's
#: billing address, VAT and tax identity and Stripe account fields. A prefix covers fields added later.
DROP_PREFIXES: tuple[str, ...] = ("billing_", "vat_", "tax_", "stripe_")

#: Keys that match ``DROP_PREFIXES`` but stay in results, at any depth (tier, event and organization payloads alike).
#: A VAT rate and the event's VAT-country warning are pricing facts, not identity. ``vat_id`` and the billing fields
#: stay dropped. ``vat_exemption_reason`` is not here: the match is by name, and on the organization it is free
#: text from the billing settings. The ticket tier tools keep it with a per-tool ``keep`` (``TIER_KEEP``).
KEEP_KEYS: frozenset[str] = frozenset({"vat_rate", "vat_country_mismatch"})

#: The tier field ``vat_exemption_reason`` is kept on the ticket tier tools only (per-tool ``keep``).
TIER_KEEP: frozenset[str] = frozenset({"vat_exemption_reason"})

ORG = "`slug` is the organization slug: get it from list_my_organizations."
EVENT = "`event_id` is the event id: get it from list_my_events or create_event."
SERIES = "`series_id` is the event series id: get it from list_my_event_series."

Confirm = Callable[[dict[str, t.Any]], str | None]


def always(notice: str) -> Confirm:
    """Confirm on every call."""
    return lambda args: notice


def when_any(notice: str, *keys: str) -> Confirm:
    """Confirm when the call sends any of ``keys``."""
    return lambda args: notice if any(k in args for k in keys) else None


def when_true(notice: str, key: str) -> Confirm:
    """Confirm when ``key`` is sent with any value other than ``False`` / ``None``.

    Fails closed: the route parses its body leniently (``"true"`` and ``1`` become ``True``), so anything
    but an explicit false must go through the preview.
    """
    return lambda args: notice if key in args and args[key] not in (False, None) else None


def unless_true(notice: str, key: str) -> Confirm:
    """Confirm unless ``key`` is true (for example ``sales_paused``)."""
    return lambda args: None if args.get(key) is True else notice


def when_equals(notice: str, key: str, value: t.Any) -> Confirm:
    """Confirm when ``args[key] == value``."""
    return lambda args: notice if args.get(key) == value else None


def read(
    name: str,
    title: str,
    description: str,
    url_name: str,
    *,
    anonymous: bool = False,
    drop: frozenset[str] = frozenset(),
    keep: frozenset[str] = frozenset(),
) -> Tool:
    """A read-only tool (GET)."""
    return Tool(
        name=name,
        title=title,
        description=description,
        url_name=url_name,
        method="GET",
        anonymous=anonymous,
        idempotent=True,
        drop=COMMON_DROP | drop,
        keep=keep,
    )


def write(
    name: str,
    title: str,
    description: str,
    url_name: str,
    method: str,
    *,
    destructive: bool = False,
    idempotent: bool | None = None,
    drop: frozenset[str] = frozenset(),
    keep: frozenset[str] = frozenset(),
    fixed: dict[str, t.Any] | None = None,
    hidden: frozenset[str] = frozenset(),
    confirm: Confirm | None = None,
    preview: tuple[tuple[str, tuple[str, ...]], ...] = (),
    require_body: bool = False,
    form: bool = False,
    restrict: dict[str, tuple[str, ...]] | None = None,
) -> Tool:
    """A write tool. ``idempotent`` defaults to true for PUT, PATCH and DELETE.

    ``require_body`` makes every body field required: for a PUT whose schema resets omitted fields to defaults.
    """
    return Tool(
        name=name,
        title=title,
        description=description,
        url_name=url_name,
        method=method,
        write=True,
        destructive=destructive,
        idempotent=method in {"PUT", "PATCH", "DELETE"} if idempotent is None else idempotent,
        drop=COMMON_DROP | drop,
        keep=keep,
        fixed=fixed or {},
        hidden=hidden,
        confirm=confirm,
        preview=preview,
        require_body=require_body,
        form=form,
        restrict=restrict or {},
    )
