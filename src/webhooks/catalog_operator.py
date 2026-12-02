"""Operator-scope event types: the platform pings and the operator summary (#1680).

The renderers keep the wording of the pings that ran before the webhooks engine. Two rules hold for PII:

- ``build_envelope`` removes each type's ``pii_fields`` when the destination has ``include_pii`` off, so every
  renderer reads them with ``.get`` and works without them.
- The Discord renderers of the ``user.*`` and ``referral.*`` types never show an email, even when the
  destination keeps PII. Only the Discord ``organization.created`` renderer shows the owner email, as before.
"""

import pydantic

from webhooks.catalog import EventSpec, register
from webhooks.models import Destination
from webhooks.types import Envelope, RenderedItem

OPERATOR = frozenset({Destination.Scope.OPERATOR})
DISCORD = Destination.Provider.DISCORD
PUSHOVER = Destination.Provider.PUSHOVER

USER_REGISTERED = "user.registered"
USER_GUEST_CREATED = "user.guest_created"
ORGANIZATION_CREATED = "organization.created"
REFERRAL_APPLICATION_SUBMITTED = "referral.application_submitted"
OPERATOR_SUMMARY = "operator.summary"

# The types a destination can subscribe to in ``event_types``. The summary is sent by cadence, not by subscription.
SUBSCRIBABLE_OPERATOR_TYPES = (
    USER_REGISTERED,
    USER_GUEST_CREATED,
    ORGANIZATION_CREATED,
    REFERRAL_APPLICATION_SUBMITTED,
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


def _render_user_registered_discord(envelope: Envelope) -> RenderedItem:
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


def _render_guest_created_discord(envelope: Envelope) -> RenderedItem:
    return RenderedItem(title="New guest user", description="👤 A new guest user was created.")


def _render_organization_created_pushover(envelope: Envelope) -> RenderedItem:
    data = envelope["data"]
    lines = [f"New organization: {data['name']}"]
    if data.get("owner_email"):
        lines.append(f"Owner: {data['owner_email']}")
    lines.append(f"We now have {data['organization_count']} organizations!")
    return RenderedItem(title="New Organization", description="\n".join(lines))


def _render_organization_created_discord(envelope: Envelope) -> RenderedItem:
    data = envelope["data"]
    owner = f" (owner: {data['owner_email']})" if data.get("owner_email") else ""
    return RenderedItem(
        title="New organization",
        description=(
            f"🏛️ New organization created: **{data['name']}**{owner}. "
            f"We now have {data['organization_count']} organizations."
        ),
    )


def _render_referral_pushover(envelope: Envelope) -> RenderedItem:
    data = envelope["data"]
    who = data.get("email") or "Someone"
    message = f"{who} wants code '{data['code']}'"
    if data.get("note") is not None:
        message += f"\n\n{data['note']}"
    return RenderedItem(title="New referral application", description=message)


def _render_referral_discord(envelope: Envelope) -> RenderedItem:
    return RenderedItem(
        title="New referral application", description=f"Someone wants referral code '{envelope['data']['code']}'."
    )


def _summary_title(envelope: Envelope) -> str:
    return (
        "Revel weekly recap"
        if envelope["data"]["cadence"] == Destination.SummaryCadence.WEEKLY
        else "Revel daily recap"
    )


def _render_summary_pushover(envelope: Envelope) -> RenderedItem:
    return RenderedItem(title=_summary_title(envelope), description=envelope["data"]["text"], standalone=True)


def _render_summary_discord(envelope: Envelope) -> RenderedItem:
    head, _, rest = str(envelope["data"]["text"]).partition("\n")
    return RenderedItem(title=head or _summary_title(envelope), description=rest)


for _spec in (
    EventSpec(
        type=USER_REGISTERED,
        scopes=OPERATOR,
        payload_schema=UserRegisteredPayload,
        pii_fields=frozenset({"email", "referrer_email"}),
        renderers={PUSHOVER: _render_user_registered_pushover, DISCORD: _render_user_registered_discord},
    ),
    EventSpec(
        type=USER_GUEST_CREATED,
        scopes=OPERATOR,
        payload_schema=UserGuestCreatedPayload,
        pii_fields=frozenset({"email", "referrer_email"}),
        renderers={PUSHOVER: _render_guest_created_pushover, DISCORD: _render_guest_created_discord},
    ),
    EventSpec(
        type=ORGANIZATION_CREATED,
        scopes=OPERATOR,
        payload_schema=OrganizationCreatedPayload,
        pii_fields=frozenset({"owner_email"}),
        renderers={PUSHOVER: _render_organization_created_pushover, DISCORD: _render_organization_created_discord},
    ),
    EventSpec(
        type=REFERRAL_APPLICATION_SUBMITTED,
        scopes=OPERATOR,
        payload_schema=ReferralApplicationSubmittedPayload,
        pii_fields=frozenset({"email", "note"}),
        renderers={PUSHOVER: _render_referral_pushover, DISCORD: _render_referral_discord},
    ),
    EventSpec(
        type=OPERATOR_SUMMARY,
        scopes=OPERATOR,
        payload_schema=OperatorSummaryPayload,
        renderers={PUSHOVER: _render_summary_pushover, DISCORD: _render_summary_discord},
    ),
):
    register(_spec)
