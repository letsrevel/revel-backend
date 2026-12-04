"""Operator-scope event types: the platform pings and the operator summary (#1680).

The renderers keep the wording of the pings that ran before the webhooks engine. Two rules hold for PII:

- ``build_envelope`` removes each type's ``pii_fields`` when the destination has ``include_pii`` off, so every
  renderer reads them with ``.get`` and works without them.
- The Discord and Slack renderers (shared channels) of the ``user.*`` and ``referral.*`` types never show an email,
  even when the destination keeps PII. Only the ``organization.created`` renderer of those two shows the owner
  email, as before.
"""

import decimal
import typing as t

import pydantic

from webhooks.catalog import EventSpec, register
from webhooks.models import Destination
from webhooks.providers.discord import escape_markdown
from webhooks.providers.slack import escape_mrkdwn
from webhooks.types import Envelope, Escape, RenderedItem, plain

OPERATOR = frozenset({Destination.Scope.OPERATOR})
DISCORD = Destination.Provider.DISCORD
PUSHOVER = Destination.Provider.PUSHOVER
SLACK = Destination.Provider.SLACK

USER_REGISTERED = "user.registered"
USER_GUEST_CREATED = "user.guest_created"
ORGANIZATION_CREATED = "organization.created"
REFERRAL_APPLICATION_SUBMITTED = "referral.application_submitted"
ORGANIZATION_FIRST_EVENT_PUBLISHED = "organization.first_event_published"
ORGANIZATION_STRIPE_CONNECTED = "organization.stripe_connected"
ORGANIZATION_STRIPE_DISCONNECTED = "organization.stripe_disconnected"
PLATFORM_FEE_COLLECTED = "platform.fee_collected"
OPERATOR_SUMMARY = "operator.summary"

# The types a destination can subscribe to in ``event_types``. The summary is sent by cadence, not by subscription.
SUBSCRIBABLE_OPERATOR_TYPES = (
    USER_REGISTERED,
    USER_GUEST_CREATED,
    ORGANIZATION_CREATED,
    REFERRAL_APPLICATION_SUBMITTED,
    ORGANIZATION_FIRST_EVENT_PUBLISHED,
    ORGANIZATION_STRIPE_CONNECTED,
    ORGANIZATION_STRIPE_DISCONNECTED,
    PLATFORM_FEE_COLLECTED,
)
REFERRAL_NOTE_LIMIT = 500


class UserRegisteredPayload(pydantic.BaseModel):
    """A registered (non-guest) user joined, or a guest converted to a registered user."""

    user_id: str
    email: str | None = None
    referrer_id: str | None = None
    referrer_email: str | None = None
    converted: bool = False
    registered_user_count: int


class UserGuestCreatedPayload(pydantic.BaseModel):
    """A guest user was created (guest RSVP or checkout)."""

    user_id: str
    email: str | None = None
    referrer_id: str | None = None
    referrer_email: str | None = None
    registered_user_count: int


class OrganizationCreatedPayload(pydantic.BaseModel):
    """An organization was created."""

    organization_id: str
    name: str
    owner_id: str | None = None
    owner_email: str | None = None
    organization_count: int


class ReferralApplicationSubmittedPayload(pydantic.BaseModel):
    """Someone applied to the referral program."""

    application_id: str
    email: str | None = None
    code: str
    note: str | None = None


class OrganizationFirstEventPublishedPayload(pydantic.BaseModel):
    """An organization published its first event (an event that left draft)."""

    organization_id: str
    organization_name: str
    organization_slug: str
    event_id: str
    event_name: str


class OrganizationStripeConnectedPayload(pydantic.BaseModel):
    """An organization can take payments through Stripe. ``first`` is true the first time it happens."""

    organization_id: str
    organization_name: str
    organization_slug: str
    source: str
    first: bool


class OrganizationStripeDisconnectedPayload(pydantic.BaseModel):
    """An organization can no longer take payments through Stripe."""

    organization_id: str
    organization_name: str
    organization_slug: str
    source: str


class FeeAmount(pydantic.BaseModel):
    """The platform fee of one currency. The amount is a decimal string in the JSON payload."""

    currency: str
    amount: decimal.Decimal


class PlatformFeeCollectedPayload(pydantic.BaseModel):
    """The platform fee that a checkout or a membership invoice collected."""

    organization_id: str
    organization_name: str
    organization_slug: str
    source: t.Literal["checkout", "membership"]
    reference: str
    amounts: list[FeeAmount]


class OperatorSummaryPayload(pydantic.BaseModel):
    """A periodic platform summary. ``text`` is the plain-text report (at most 1024 characters)."""

    cadence: Destination.SummaryCadence
    period_start: pydantic.AwareDatetime
    period_end: pydantic.AwareDatetime
    text: str


def _render_user_registered_pushover(envelope: Envelope) -> RenderedItem:
    data = envelope["data"]
    converted = " (converted from guest)" if data.get("converted") else ""
    email = data.get("email")
    lines = [f"New user joined{converted}" + (f": {email}" if email else "")]
    if data.get("referrer_email"):
        lines.append(f"Referred by: {data['referrer_email']}")
    lines.append(f"We now have {data['registered_user_count']} users!")
    return RenderedItem(title="New User", description="\n".join(lines))


def _render_user_registered_chat(envelope: Envelope, esc: Escape) -> RenderedItem:
    count = envelope["data"]["registered_user_count"]
    return RenderedItem(title="New user", description=f"🎉 A new user joined! We now have {count} users.")


def _render_guest_created_pushover(envelope: Envelope) -> RenderedItem:
    data = envelope["data"]
    email = data.get("email")
    lines = ["New guest user joined" + (f": {email}" if email else "")]
    if data.get("referrer_email"):
        lines.append(f"Referred by: {data['referrer_email']}")
    lines.append(f"We now have {data['registered_user_count']} users!")
    return RenderedItem(title="New Guest User", description="\n".join(lines))


def _render_guest_created_chat(envelope: Envelope, esc: Escape) -> RenderedItem:
    return RenderedItem(title="New guest user", description="👤 A new guest user was created.")


def _render_organization_created_pushover(envelope: Envelope) -> RenderedItem:
    data = envelope["data"]
    lines = [f"New organization: {data['name']}"]
    if data.get("owner_email"):
        lines.append(f"Owner: {data['owner_email']}")
    lines.append(f"We now have {data['organization_count']} organizations!")
    return RenderedItem(title="New Organization", description="\n".join(lines))


def _owner_email(email: str, esc: Escape) -> str:
    """Show the address literally and copyable.

    On Slack, a code span shows the address as it is. Slack escaping adds zero-width spaces, which break a copied
    address, so it is only the fallback for an address that contains a backtick or ``**`` (the Slack provider turns
    ``**`` into bold, also in a code span). Discord escapes copy cleanly.
    """
    if esc is escape_mrkdwn and "`" not in email and "**" not in email:
        return f"`{email}`"
    return esc(email)


def _render_organization_created_chat(envelope: Envelope, esc: Escape) -> RenderedItem:
    data = envelope["data"]
    owner = f" (owner: {_owner_email(data['owner_email'], esc)})" if data.get("owner_email") else ""
    return RenderedItem(
        title="New organization",
        description=(
            f"🏛️ New organization created: **{esc(data['name'])}**{owner}. "
            f"We now have {data['organization_count']} organizations."
        ),
    )


def _render_first_event_pushover(envelope: Envelope) -> RenderedItem:
    data = envelope["data"]
    return RenderedItem(
        title="First event published",
        description=f"{data['organization_name']} published its first event: {data['event_name']}",
    )


def _render_first_event_chat(envelope: Envelope, esc: Escape) -> RenderedItem:
    data = envelope["data"]
    return RenderedItem(
        title="First event published",
        description=(
            f"🎪 **{esc(data['organization_name'])}** published its first event: **{esc(data['event_name'])}**."
        ),
    )


def _render_stripe_connected_pushover(envelope: Envelope) -> RenderedItem:
    data = envelope["data"]
    when = "for the first time" if data.get("first") else "again"
    return RenderedItem(title="Stripe connected", description=f"{data['organization_name']} connected Stripe {when}.")


def _render_stripe_connected_chat(envelope: Envelope, esc: Escape) -> RenderedItem:
    data = envelope["data"]
    when = "for the first time" if data.get("first") else "again"
    return RenderedItem(
        title="Stripe connected", description=f"💳 **{esc(data['organization_name'])}** connected Stripe {when}."
    )


def _render_stripe_disconnected_pushover(envelope: Envelope) -> RenderedItem:
    data = envelope["data"]
    return RenderedItem(
        title="Stripe disconnected", description=f"{data['organization_name']} can no longer take payments."
    )


def _render_stripe_disconnected_chat(envelope: Envelope, esc: Escape) -> RenderedItem:
    data = envelope["data"]
    return RenderedItem(
        title="Stripe disconnected", description=f"⚠️ **{esc(data['organization_name'])}** can no longer take payments."
    )


def _fee_text(envelope: Envelope, esc: Escape = plain) -> str:
    data = envelope["data"]
    amounts = " + ".join(f"{a['amount']} {a['currency']}" for a in data["amounts"])
    return f"Fee collected: {amounts} from {esc(data['organization_name'])} ({data['source']})"


def _render_fee_pushover(envelope: Envelope) -> RenderedItem:
    return RenderedItem(title="Fee collected", description=_fee_text(envelope))


def _render_fee_chat(envelope: Envelope, esc: Escape) -> RenderedItem:
    return RenderedItem(title="Fee collected", description=f"💰 {_fee_text(envelope, esc)}")


def _render_referral_pushover(envelope: Envelope) -> RenderedItem:
    data = envelope["data"]
    who = data.get("email") or "Someone"
    message = f"{who} wants code '{data['code']}'"
    if data.get("note") is not None:
        message += f"\n\n{data['note']}"
    return RenderedItem(title="New referral application", description=message)


def _render_referral_chat(envelope: Envelope, esc: Escape) -> RenderedItem:
    return RenderedItem(
        title="New referral application", description=f"Someone wants referral code '{esc(envelope['data']['code'])}'."
    )


def _summary_title(envelope: Envelope) -> str:
    return (
        "Revel weekly recap"
        if envelope["data"]["cadence"] == Destination.SummaryCadence.WEEKLY
        else "Revel daily recap"
    )


def _render_summary_pushover(envelope: Envelope) -> RenderedItem:
    return RenderedItem(title=_summary_title(envelope), description=envelope["data"]["text"], standalone=True)


def _render_summary_chat(envelope: Envelope, esc: Escape) -> RenderedItem:
    head, _, rest = str(envelope["data"]["text"]).partition("\n")
    return RenderedItem(title=esc(head) or _summary_title(envelope), description=esc(rest))


def _chat(render: t.Callable[[Envelope, Escape], RenderedItem]) -> dict[str, t.Any]:
    """Return the Discord and Slack renderers: the chat renderer with the escape filter of each format."""
    return {
        DISCORD: lambda envelope: render(envelope, escape_markdown),
        SLACK: lambda envelope: render(envelope, escape_mrkdwn),
    }


for _spec in (
    EventSpec(
        type=USER_REGISTERED,
        scopes=OPERATOR,
        payload_schema=UserRegisteredPayload,
        pii_fields=frozenset({"email", "referrer_email"}),
        renderers={
            PUSHOVER: _render_user_registered_pushover,
            **_chat(_render_user_registered_chat),
        },
    ),
    EventSpec(
        type=USER_GUEST_CREATED,
        scopes=OPERATOR,
        payload_schema=UserGuestCreatedPayload,
        pii_fields=frozenset({"email", "referrer_email"}),
        renderers={
            PUSHOVER: _render_guest_created_pushover,
            **_chat(_render_guest_created_chat),
        },
    ),
    EventSpec(
        type=ORGANIZATION_CREATED,
        scopes=OPERATOR,
        payload_schema=OrganizationCreatedPayload,
        pii_fields=frozenset({"owner_email"}),
        renderers={
            PUSHOVER: _render_organization_created_pushover,
            **_chat(_render_organization_created_chat),
        },
    ),
    EventSpec(
        type=REFERRAL_APPLICATION_SUBMITTED,
        scopes=OPERATOR,
        payload_schema=ReferralApplicationSubmittedPayload,
        pii_fields=frozenset({"email", "note"}),
        renderers={
            PUSHOVER: _render_referral_pushover,
            **_chat(_render_referral_chat),
        },
    ),
    EventSpec(
        type=ORGANIZATION_FIRST_EVENT_PUBLISHED,
        scopes=OPERATOR,
        payload_schema=OrganizationFirstEventPublishedPayload,
        renderers={
            PUSHOVER: _render_first_event_pushover,
            **_chat(_render_first_event_chat),
        },
    ),
    EventSpec(
        type=ORGANIZATION_STRIPE_CONNECTED,
        scopes=OPERATOR,
        payload_schema=OrganizationStripeConnectedPayload,
        renderers={
            PUSHOVER: _render_stripe_connected_pushover,
            **_chat(_render_stripe_connected_chat),
        },
    ),
    EventSpec(
        type=ORGANIZATION_STRIPE_DISCONNECTED,
        scopes=OPERATOR,
        payload_schema=OrganizationStripeDisconnectedPayload,
        renderers={
            PUSHOVER: _render_stripe_disconnected_pushover,
            **_chat(_render_stripe_disconnected_chat),
        },
    ),
    EventSpec(
        type=PLATFORM_FEE_COLLECTED,
        scopes=OPERATOR,
        payload_schema=PlatformFeeCollectedPayload,
        renderers={PUSHOVER: _render_fee_pushover, **_chat(_render_fee_chat)},
    ),
    EventSpec(
        type=OPERATOR_SUMMARY,
        scopes=OPERATOR,
        payload_schema=OperatorSummaryPayload,
        renderers={
            PUSHOVER: _render_summary_pushover,
            **_chat(_render_summary_chat),
        },
    ),
):
    register(_spec)
