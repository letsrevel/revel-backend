"""A group ticket reads as ONE ticket on every user-facing read path (#1770).

The lead is the ticket; the companions are internal rows. The API shows ``group_size`` and the other people's
names, never ``group_id``, and never a companion row. Capacity and attendee counts keep counting people.
"""

import typing as t

import pytest
from django.db import connection
from django.test.client import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from accounts.models import RevelUser
from events.models import Event, Organization, Ticket, TicketTier
from events.service import ticket_group, ticket_service
from events.tests.cart_helpers import to_cart
from events.tests.test_service.group_ticket_helpers import buy_group, lead_and_companions, make_event, make_tier

pytestmark = pytest.mark.django_db


@pytest.fixture
def event(organization: Organization) -> Event:
    return make_event(organization)


@pytest.fixture
def offline_tier(event: Event) -> TicketTier:
    return make_tier(event, TicketTier.PaymentMethod.OFFLINE)


@pytest.fixture
def group(event: Event, offline_tier: TicketTier, member_user: RevelUser) -> tuple[Ticket, list[Ticket]]:
    return lead_and_companions(buy_group(event, offline_tier, member_user))


def _assert_group_row(row: dict[str, object], lead: Ticket, companions: list[Ticket]) -> None:
    assert row["id"] == str(lead.pk)
    assert row["group_size"] == 3
    assert "group_id" not in row
    members = t_members(row)
    assert {m["id"] for m in members} == {str(c.pk) for c in companions}
    assert {m["guest_name"] for m in members} == {c.guest_name for c in companions}


def t_members(row: dict[str, object]) -> list[dict[str, str]]:
    members = row["group_members"]
    assert isinstance(members, list)
    return members


class TestMyTickets:
    def test_rename_never_answers_with_another_users_lead(
        self, nonmember_client: Client, nonmember_user: RevelUser, group: tuple[Ticket, list[Ticket]]
    ) -> None:
        """A companion owned by someone else than its lead (a split group) gets a 404, not the lead's data."""
        lead, companions = group
        Ticket.objects.filter(pk=companions[0].pk).update(user=nonmember_user)

        response = nonmember_client.patch(
            reverse("api:dashboard_update_ticket_guest_name", kwargs={"ticket_id": companions[0].pk}),
            data={"guest_name": "Renamed"},
            content_type="application/json",
        )

        assert response.status_code == 404
        assert str(lead.pk) not in response.content.decode()
        companions[0].refresh_from_db()
        assert companions[0].guest_name != "Renamed"  # refused before the write

    def test_cancellation_preview_never_shows_another_users_lead(
        self, nonmember_client: Client, nonmember_user: RevelUser, group: tuple[Ticket, list[Ticket]]
    ) -> None:
        """The preview shows the lead's money: a split group's companion owner gets 403 (#1770)."""
        _lead, companions = group
        Ticket.objects.filter(pk=companions[0].pk).update(user=nonmember_user)

        response = nonmember_client.get(
            reverse("api:ticket_cancellation_preview", kwargs={"ticket_id": str(companions[0].pk)})
        )

        assert response.status_code == 403

    def test_a_group_is_one_row(self, member_client: Client, group: tuple[Ticket, list[Ticket]]) -> None:
        lead, companions = group

        response = member_client.get(reverse("api:dashboard_tickets"))

        assert response.status_code == 200
        rows = response.json()["results"]
        assert len(rows) == 1
        _assert_group_row(rows[0], lead, companions)

    def test_a_single_ticket_has_no_group(self, member_client: Client, event: Event, member_user: RevelUser) -> None:
        tier = make_tier(event, TicketTier.PaymentMethod.OFFLINE, size=1)
        buy_group(event, tier, member_user)

        row = member_client.get(reverse("api:dashboard_tickets")).json()["results"][0]

        assert row["group_size"] is None
        assert row["group_members"] == []

    def test_query_count_does_not_grow_with_groups(
        self, member_client: Client, event: Event, offline_tier: TicketTier, member_user: RevelUser
    ) -> None:
        buy_group(event, offline_tier, member_user)
        with CaptureQueriesContext(connection) as one:
            member_client.get(reverse("api:dashboard_tickets"))
        for _ in range(3):
            buy_group(event, offline_tier, member_user)

        with CaptureQueriesContext(connection) as four:
            rows = member_client.get(reverse("api:dashboard_tickets")).json()["results"]

        assert len(rows) == 4
        assert len(four.captured_queries) == len(one.captured_queries)


class TestEventStatus:
    def test_the_users_event_status_lists_the_lead_only(
        self, event: Event, member_user: RevelUser, group: tuple[Ticket, list[Ticket]]
    ) -> None:
        lead, _companions = group
        Event.objects.filter(pk=event.pk).update(max_tickets_per_user=5)
        event.refresh_from_db()

        status = ticket_service.get_user_event_status(event, member_user)

        assert isinstance(status, ticket_service.UserEventStatus)
        assert [tk.pk for tk in status.tickets] == [lead.pk]
        assert status.event_remaining == 2  # the limit still counts every person: the group holds three places


class TestCheckoutResponse:
    def test_the_checkout_response_is_one_ticket(
        self, member_client: Client, event: Event, offline_tier: TicketTier
    ) -> None:
        url = reverse("api:multi_tier_checkout", kwargs={"event_id": event.pk})

        response = member_client.post(
            url,
            data=to_cart(offline_tier, tickets=[{"guest_name": "A"}, {"guest_name": "B"}, {"guest_name": "C"}]),
            content_type="application/json",
        )

        assert response.status_code == 200, response.content
        tickets = response.json()["tickets"]
        assert len(tickets) == 1
        assert tickets[0]["group_size"] == 3
        assert "group_id" not in tickets[0]
        assert len(tickets[0]["group_members"]) == 2
        assert Ticket.objects.filter(event=event).count() == 3  # three places taken


class TestAdminReadPaths:
    def _list(self, client: Client, event: Event, **params: str | int) -> list[dict[str, object]]:
        response = client.get(reverse("api:list_tickets", kwargs={"event_id": event.pk}), {"page_size": 100, **params})
        assert response.status_code == 200
        return t.cast(list[dict[str, object]], response.json()["results"])

    def test_the_list_shows_the_lead_only(
        self, organization_owner_client: Client, event: Event, group: tuple[Ticket, list[Ticket]]
    ) -> None:
        lead, companions = group

        rows = self._list(organization_owner_client, event)

        assert len(rows) == 1
        _assert_group_row(rows[0], lead, companions)

    def test_a_companions_name_finds_the_lead(
        self, organization_owner_client: Client, event: Event, group: tuple[Ticket, list[Ticket]]
    ) -> None:
        lead, companions = group
        Ticket.objects.filter(pk=companions[0].pk).update(guest_name="Zebediah Quux")

        rows = self._list(organization_owner_client, event, search="zebediah")

        assert [r["id"] for r in rows] == [str(lead.pk)]
        assert self._list(organization_owner_client, event, search="nobody-at-all") == []

    def test_get_ticket_with_a_companion_id_returns_the_lead(
        self, organization_owner_client: Client, event: Event, group: tuple[Ticket, list[Ticket]]
    ) -> None:
        lead, companions = group

        response = organization_owner_client.get(
            reverse("api:get_ticket", kwargs={"event_id": event.pk, "ticket_id": companions[0].pk})
        )

        assert response.status_code == 200
        _assert_group_row(response.json(), lead, companions)

    def test_confirm_payment_with_a_companion_id_returns_the_lead(
        self, organization_owner_client: Client, event: Event, offline_tier: TicketTier, member_user: RevelUser
    ) -> None:
        lead, companions = lead_and_companions(buy_group(event, offline_tier, member_user))
        assert lead.status == Ticket.TicketStatus.PENDING

        response = organization_owner_client.post(
            reverse("api:confirm_ticket_payment", kwargs={"event_id": event.pk, "ticket_id": companions[0].pk}),
            content_type="application/json",
        )

        assert response.status_code == 200, response.content
        _assert_group_row(response.json(), lead, companions)
        assert response.json()["status"] == Ticket.TicketStatus.ACTIVE
        assert set(Ticket.objects.filter(group_id=lead.pk).values_list("status", flat=True)) == {
            Ticket.TicketStatus.ACTIVE
        }

    def test_cancel_with_a_companion_id_returns_the_lead(
        self, organization_owner_client: Client, event: Event, group: tuple[Ticket, list[Ticket]]
    ) -> None:
        lead, companions = group

        response = organization_owner_client.post(
            reverse("api:cancel_ticket", kwargs={"event_id": event.pk, "ticket_id": companions[1].pk}),
            content_type="application/json",
        )

        assert response.status_code == 200, response.content
        _assert_group_row(response.json(), lead, companions)
        assert set(Ticket.objects.filter(group_id=lead.pk).values_list("status", flat=True)) == {
            Ticket.TicketStatus.CANCELLED
        }

    def test_renaming_a_member_returns_the_lead(
        self, organization_owner_client: Client, event: Event, group: tuple[Ticket, list[Ticket]]
    ) -> None:
        lead, companions = group

        response = organization_owner_client.patch(
            reverse("api:admin_update_ticket_guest_name", kwargs={"event_id": event.pk, "ticket_id": companions[0].pk}),
            data={"guest_name": "Renamed"},
            content_type="application/json",
        )

        assert response.status_code == 200, response.content
        body = response.json()
        assert body["id"] == str(lead.pk)
        assert "Renamed" in {m["guest_name"] for m in t_members(body)}

    def test_attribution_counts_a_group_once(
        self, organization_owner_client: Client, event: Event, group: tuple[Ticket, list[Ticket]]
    ) -> None:
        response = organization_owner_client.get(
            reverse("api:ticket_attribution_breakdown", kwargs={"event_id": event.pk})
        )

        assert response.status_code == 200
        assert sum(bucket["count"] for bucket in response.json()) == 1


class TestWalletAndPdf:
    def test_a_companion_has_no_pdf_or_pass(self, member_client: Client, group: tuple[Ticket, list[Ticket]]) -> None:
        _lead, companions = group

        pdf = member_client.get(reverse("api:ticket_pdf_download", kwargs={"ticket_id": companions[0].pk}))
        apple = member_client.get(reverse("api:ticket_apple_wallet_pass", kwargs={"ticket_id": companions[0].pk}))
        google = member_client.get(reverse("api:ticket_google_wallet_pass", kwargs={"ticket_id": companions[0].pk}))

        assert (pdf.status_code, apple.status_code, google.status_code) == (404, 404, 404)

    def test_the_lead_pass_carries_the_group_line(self, group: tuple[Ticket, list[Ticket]]) -> None:
        from events.compliance.enforcement import ticket_fields

        lead, companions = group

        fields = {f.key: f for f in ticket_fields(Ticket.objects.full().get(pk=lead.pk))}

        assert fields["group"].label == "Group ticket"
        assert fields["group"].value.startswith("Admits 3 (")
        assert all(c.guest_name in fields["group"].value for c in companions)

    def test_a_single_ticket_pass_has_no_group_line(self, event: Event, member_user: RevelUser) -> None:
        from events.compliance.enforcement import ticket_fields

        tier = make_tier(event, TicketTier.PaymentMethod.OFFLINE, size=1)
        (single,) = buy_group(event, tier, member_user)

        assert "group" not in {f.key for f in ticket_fields(Ticket.objects.full().get(pk=single.pk))}


class TestCountsStayAtN:
    def test_capacity_and_attendee_counts_count_every_person(
        self, event: Event, offline_tier: TicketTier, group: tuple[Ticket, list[Ticket]]
    ) -> None:
        offline_tier.refresh_from_db()

        assert offline_tier.quantity_sold == 3
        assert Ticket.objects.filter(event=event).exclude(status=Ticket.TicketStatus.CANCELLED).count() == 3
        assert Ticket.objects.user_facing().filter(event=event).count() == 1
        assert ticket_group.lead_of(group[1][0]).pk == group[0].pk
