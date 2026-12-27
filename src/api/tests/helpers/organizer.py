"""An organizer who sets everything up through the API, so a test never starts from a state that the API refuses."""

import dataclasses
import typing as t
from datetime import timedelta

from django.utils import timezone

from accounts.models import RevelUser
from api.tests.helpers.access import act, assert_accepted
from api.tests.helpers.viewers import person
from events.models import (
    Event,
    EventSeries,
    MembershipTier,
    Organization,
    OrganizationMember,
    OrganizationQuestionnaire,
    SeriesPass,
    TicketTier,
)
from events.tests.payment_step_helpers import make_stripe_ready


@dataclasses.dataclass(frozen=True)
class Hall:
    """The ids of a venue with one sector, and of its seats."""

    venue_id: str
    sector_id: str
    seat_ids: list[str]


class Organizer:
    """The owner of one public organization."""

    def __init__(self, name: str = "House of Rules") -> None:
        """Create the owner and the organization. Its public visibility is the only field written directly."""
        self.owner: RevelUser = person("owner")
        self.organization = Organization.objects.create(
            name=name,
            slug=name.lower().replace(" ", "-"),
            owner=self.owner,
            visibility=Organization.Visibility.PUBLIC,
            accept_membership_requests=True,
            contact_email=self.owner.email,
            contact_email_verified=True,
        )
        self._events = 0
        self._halls = 0

    @property
    def slug(self) -> str:
        """The slug of the organization."""
        return self.organization.slug

    def do(self, method: str, url_name: str, payload: t.Any = None, **url_kwargs: t.Any) -> dict[str, t.Any]:
        """A step of the owner that must succeed."""
        return assert_accepted(act(self.owner, method, url_name, payload, **url_kwargs))

    def event(self, **fields: t.Any) -> Event:
        """An open, public RSVP event next week without a limit; ``fields`` override. It has no ticket tier."""
        self._events += 1
        start = timezone.now() + timedelta(days=7)
        payload = {
            "name": f"Evening {self._events}",
            "start": start.isoformat(),
            "end": (start + timedelta(hours=3)).isoformat(),
            "status": "open",
            "visibility": "public",
            "event_type": "public",
            "require_ticket_names": False,
            **fields,
        }
        event = Event.objects.get(pk=self.do("POST", "create_event", payload, slug=self.slug)["id"])
        for tier in event.ticket_tiers.all():  # a ticketed event starts with a default tier
            response = act(self.owner, "DELETE", "delete_ticket_tier", event_id=event.pk, tier_id=tier.pk)
            assert response.status_code in (200, 204), response.content
        return event

    def take_online_payments(self) -> None:
        """Connect the organization to the (faked) payment service and fill in its billing details."""
        make_stripe_ready(self.organization)
        billing = {
            "vat_country_code": "AT",
            "billing_name": self.organization.name,
            "billing_address": "Example Street 1, 1010 Vienna",
        }
        self.do("PATCH", "update_billing_info", billing, slug=self.slug)

    def open_waitlist(self, event: Event, **settings: t.Any) -> None:
        """Open the waitlist: a free place goes to the next person for one day."""
        payload = {"waitlist_open": True, "waitlist_time_window": "P1D", "waitlist_batch_size": 1, **settings}
        self.do("PATCH", "update_waitlist_settings", payload, event_id=event.pk)

    def set_status(self, event: Event, status: str, **payload: t.Any) -> None:
        """Open, close or cancel an event."""
        self.do("POST", "update_event_status", payload, event_id=event.pk, status=status)

    def tier(self, event: Event, **fields: t.Any) -> TicketTier:
        """A free tier that anyone may buy; ``fields`` override."""
        payload = {"name": "Entry", "payment_method": "free", "price": "0", **fields}
        return TicketTier.objects.get(pk=self.do("POST", "create_ticket_tier", payload, event_id=event.pk)["id"])

    def hall(self, seats: int = 3, **sector: t.Any) -> Hall:
        """A venue with one sector and the seats A1, A2, ...; without seats it is a standing area."""
        self._halls += 1
        venue = self.do("POST", "create_organization_venue", {"name": f"Hall {self._halls}"}, slug=self.slug)
        payload = {
            "name": "Floor",
            "kind": "seated" if seats else "standing",
            "seats": [
                {"label": f"A{number}", "row_label": "A", "number": number, "adjacency_index": number - 1}
                for number in range(1, seats + 1)
            ],
            **sector,
        }
        created = self.do("POST", "create_venue_sector", payload, slug=self.slug, venue_id=venue["id"])
        return Hall(venue["id"], created["id"], [seat["id"] for seat in created["seats"]])

    def link(self, event: Event, uses: int = 1, tiers: t.Sequence[TicketTier] = (), **waivers: bool) -> str:
        """An invitation link; return its code."""
        payload = {
            "max_uses": uses,
            "grants_invitation": True,
            "invitation_payload": waivers,
            "ticket_tier_ids": [str(tier.pk) for tier in tiers],
        }
        return str(self.do("POST", "create_event_token", payload, event_id=event.pk)["id"])

    def invite(self, event: Event, email: str, tiers: t.Sequence[TicketTier] = (), **waivers: bool) -> None:
        """A personal invitation."""
        payload = {"emails": [email], "tier_ids": [str(tier.pk) for tier in tiers], **waivers}
        self.do("POST", "create_direct_invitations", payload, event_id=event.pk)

    def questionnaire(self, *events: Event, **fields: t.Any) -> OrganizationQuestionnaire:
        """A published admission questionnaire that staff review by hand, asked at ``events``."""
        payload = {"name": "Screening", "min_score": "0", "evaluation_mode": "manual", "max_attempts": 1, **fields}
        created = self.do("POST", "create_questionnaire", payload, organization_id=self.organization.pk)
        pk = created["id"]
        self.do("POST", "update_questionnaire_status", org_questionnaire_id=pk, status="published")
        ids = [str(event.pk) for event in events]
        self.do("PUT", "replace_questionnaire_events", {"event_ids": ids}, org_questionnaire_id=pk)
        return OrganizationQuestionnaire.objects.get(pk=pk)

    def membership_tier(self, name: str, **fields: t.Any) -> MembershipTier:
        """A membership level."""
        created = self.do("POST", "create_membership_tier", {"name": name, **fields}, slug=self.slug)
        return MembershipTier.objects.get(pk=created["id"])

    def add_member(self, user: RevelUser, tier: MembershipTier | None = None) -> OrganizationMember:
        """A person who is an active member already (start state, written directly)."""
        return OrganizationMember.objects.create(organization=self.organization, user=user, tier=tier)

    def set_member(self, user: RevelUser, **fields: t.Any) -> None:
        """Change the status or the level of a member on the member page."""
        self.do("PUT", "update_organization_member", fields, slug=self.slug, user_id=user.pk)

    def ban(self, email: str) -> None:
        """Put an email address on the blacklist."""
        payload = {"email": email, "reason": "House rules"}
        self.do("POST", "create_blacklist_entry", payload, slug=self.slug)

    def series(self, name: str = "Season") -> EventSeries:
        """An event series."""
        return EventSeries.objects.get(pk=self.do("POST", "create_event_series", {"name": name}, slug=self.slug)["id"])

    def series_pass(self, series: EventSeries, tiers: t.Sequence[TicketTier], **fields: t.Any) -> SeriesPass:
        """A free pass for the events of ``tiers``; ``fields`` override."""
        payload = {
            "name": "Season pass",
            "price": "0",
            "pro_rata_discount": "0",
            "payment_method": "free",
            "tier_links": [{"event_id": str(tier.event_id), "tier_id": str(tier.pk)} for tier in tiers],
            **fields,
        }
        return SeriesPass.objects.get(pk=self.do("POST", "create_series_pass", payload, series_id=series.pk)["id"])
