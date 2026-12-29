"""Ticket tiers that take day members for other people: the limit, the organizer notice and the flags (#2072)."""

import json
import typing as t

import pytest
from django.db import connection
from django.test.client import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from accounts.models import RevelUser
from events.models import (
    DayMemberNoticeConfirmation,
    Event,
    MembershipTier,
    Organization,
    OrganizationQuestionnaire,
    OrganizationStaff,
    TicketTier,
)
from events.service import day_member_copy
from events.service.day_member_notice import day_members_allowed
from events.service.ticket_tier_deletion_service import delete_ticket_tier
from mcp_server.tests.conftest import make_token
from oauth.models import OAuthApplication
from oauth.tests.conftest import oauth_app, oauth_provider, rsa_private_key_pem  # noqa: F401  (fixtures)
from questionnaires.models import Questionnaire

pytestmark = pytest.mark.django_db

VERSION = day_member_copy.NOTICE_VERSION
NOTICE_REQUIRED = "day_member_notice_required"
CONTACT_REQUIRED = "day_member_contact_required"


@pytest.fixture(autouse=True)
def contact(organization: Organization) -> None:
    """The organization has a verified contact email."""
    Organization.objects.filter(pk=organization.pk).update(contact_email="a@org.test", contact_email_verified=True)
    organization.refresh_from_db()


@pytest.fixture
def temp_tier(organization: Organization) -> MembershipTier:
    return MembershipTier.objects.create(organization=organization, name="Day", kind=MembershipTier.Kind.TEMPORARY)


def _send(client: Client, method: str, url: str, payload: dict[str, t.Any]) -> t.Any:
    return getattr(client, method)(url, data=json.dumps(payload), content_type="application/json")


def _create(client: Client, event: Event, temp_tier: MembershipTier | None, limit: int | None, **extra: t.Any) -> t.Any:
    url = reverse("api:create_ticket_tier", kwargs={"event_id": event.pk})
    payload: dict[str, t.Any] = {"name": "Day ticket", "price": "0", "currency": "EUR", "max_tickets_per_user": limit}
    if temp_tier:
        payload["grants_membership_tier_id"] = str(temp_tier.pk)
    return _send(client, "post", url, {**payload, **extra})


def _update(client: Client, tier: TicketTier, **payload: t.Any) -> t.Any:
    url = reverse("api:update_ticket_tier", kwargs={"event_id": tier.event_id, "tier_id": tier.pk})
    return _send(client, "put", url, payload)


def _tier(event: Event, temp_tier: MembershipTier | None, limit: int = 1, name: str = "Tier") -> TicketTier:
    return TicketTier.objects.create(
        event=event, name=name, max_tickets_per_user=limit, grants_membership_tier=temp_tier
    )


def _confirm(tier: TicketTier, user: RevelUser, version: str = VERSION) -> DayMemberNoticeConfirmation:
    return DayMemberNoticeConfirmation.objects.create(
        organization=tier.event.organization,
        tier=tier,
        tier_name=tier.name,
        user=user,
        user_email=user.email,
        version=version,
        confirmed_at=timezone.now(),
    )


def _questionnaire(
    organization: Organization,
    *,
    status: str = Questionnaire.QuestionnaireStatus.PUBLISHED,
    kind: str = OrganizationQuestionnaire.QuestionnaireType.ADMISSION,
) -> OrganizationQuestionnaire:
    questionnaire = Questionnaire.objects.create(name="Q", status=status)
    return OrganizationQuestionnaire.objects.create(
        organization=organization, questionnaire=questionnaire, questionnaire_type=kind
    )


def _code(response: t.Any) -> str:
    assert response.status_code == 400, response.content
    return t.cast(str, response.json()["code"])


class TestLimit:
    @pytest.mark.parametrize("limit", [2, 10])
    def test_above_one_records_the_confirmation(
        self,
        organization_owner_client: Client,
        organization_owner_user: RevelUser,
        event: Event,
        temp_tier: MembershipTier,
        limit: int,
    ) -> None:
        response = _create(organization_owner_client, event, temp_tier, limit, day_member_notice_version=VERSION)

        assert response.status_code == 200, response.content
        row = DayMemberNoticeConfirmation.objects.get()
        assert (str(row.tier_id), row.tier_name) == (response.json()["id"], "Day ticket")
        assert (row.organization_id, row.user_id) == (event.organization_id, organization_owner_user.pk)
        assert (row.user_email, row.version) == (organization_owner_user.email, VERSION)
        assert response.json()["day_member_notice"]["version"] == VERSION

    def test_one_needs_nothing(
        self, organization_owner_client: Client, event: Event, temp_tier: MembershipTier
    ) -> None:
        Organization.objects.update(contact_email_verified=False)
        response = _create(organization_owner_client, event, temp_tier, 1, day_member_notice_version=VERSION)

        assert response.status_code == 200, response.content
        assert response.json()["day_member_notice"] is None
        assert not DayMemberNoticeConfirmation.objects.exists()

    def test_above_one_without_a_grant_needs_nothing(self, organization_owner_client: Client, event: Event) -> None:
        assert _create(organization_owner_client, event, None, 5).status_code == 200
        assert not DayMemberNoticeConfirmation.objects.exists()

    @pytest.mark.parametrize("limit", [None, 0, 11])
    def test_outside_the_range_saves_nothing(
        self, organization_owner_client: Client, event: Event, temp_tier: MembershipTier, limit: int | None
    ) -> None:
        response = _create(organization_owner_client, event, temp_tier, limit, day_member_notice_version=VERSION)

        assert response.status_code == 400, response.content
        assert "max_tickets_per_user" in response.json()["errors"]
        assert not TicketTier.objects.filter(name="Day ticket").exists()
        assert not DayMemberNoticeConfirmation.objects.exists()


class TestRefusals:
    @pytest.mark.parametrize("version", [None, "2000-01-01"])
    def test_create_without_the_current_version(
        self, organization_owner_client: Client, event: Event, temp_tier: MembershipTier, version: str | None
    ) -> None:
        response = _create(organization_owner_client, event, temp_tier, 3, day_member_notice_version=version)

        assert _code(response) == NOTICE_REQUIRED
        assert not TicketTier.objects.filter(name="Day ticket").exists()
        assert not DayMemberNoticeConfirmation.objects.exists()

    @pytest.mark.parametrize("version", [None, "2000-01-01"])
    def test_update_without_the_current_version(
        self, organization_owner_client: Client, event: Event, temp_tier: MembershipTier, version: str | None
    ) -> None:
        tier = _tier(event, temp_tier)

        response = _update(
            organization_owner_client, tier, name="New", max_tickets_per_user=3, day_member_notice_version=version
        )

        assert _code(response) == NOTICE_REQUIRED
        tier.refresh_from_db()
        assert (tier.name, tier.max_tickets_per_user) == ("Tier", 1)
        assert not DayMemberNoticeConfirmation.objects.exists()

    def test_adding_the_grant_to_a_tier_with_a_higher_limit(
        self, organization_owner_client: Client, event: Event, temp_tier: MembershipTier
    ) -> None:
        tier = _tier(event, None, 4)

        response = _update(organization_owner_client, tier, grants_membership_tier_id=str(temp_tier.pk))

        assert _code(response) == NOTICE_REQUIRED
        tier.refresh_from_db()
        assert tier.grants_membership_tier_id is None

    @pytest.mark.parametrize("contact_email, verified", [(None, False), ("a@org.test", False), (None, True)])
    def test_contact_is_checked_first(
        self,
        organization_owner_client: Client,
        event: Event,
        temp_tier: MembershipTier,
        contact_email: str | None,
        verified: bool,
    ) -> None:
        Organization.objects.update(contact_email=contact_email, contact_email_verified=verified)
        tier = _tier(event, temp_tier)

        assert _code(_update(organization_owner_client, tier, max_tickets_per_user=3)) == CONTACT_REQUIRED
        response = _create(organization_owner_client, event, temp_tier, 3, day_member_notice_version=VERSION)
        assert _code(response) == CONTACT_REQUIRED
        tier.refresh_from_db()
        assert tier.max_tickets_per_user == 1
        assert not TicketTier.objects.filter(name="Day ticket").exists()
        assert not DayMemberNoticeConfirmation.objects.exists()

    @pytest.mark.usefixtures("oauth_provider")
    def test_an_app_token_cannot_confirm(
        self,
        event: Event,
        temp_tier: MembershipTier,
        organization_owner_user: RevelUser,
        oauth_app: OAuthApplication,  # noqa: F811
    ) -> None:
        organization_owner_user.email_verified = True
        organization_owner_user.save(update_fields=["email_verified"])
        client = Client(HTTP_AUTHORIZATION=f"Bearer {make_token(organization_owner_user, oauth_app, resource=[])}")
        tier = _tier(event, temp_tier)

        response = _create(client, event, temp_tier, 3, day_member_notice_version=VERSION)
        assert _code(response) == NOTICE_REQUIRED
        response = _update(client, tier, max_tickets_per_user=3, day_member_notice_version=VERSION)
        assert _code(response) == NOTICE_REQUIRED
        assert not DayMemberNoticeConfirmation.objects.exists()
        # A tier that a person confirmed is editable by the app.
        _confirm(tier, organization_owner_user)
        TicketTier.objects.filter(pk=tier.pk).update(max_tickets_per_user=3)
        assert _update(client, tier, name="By app").status_code == 200


class TestConfirmedTier:
    def test_edits_freely_after_a_new_version_and_without_a_contact(
        self,
        organization_owner_client: Client,
        organization_owner_user: RevelUser,
        event: Event,
        temp_tier: MembershipTier,
    ) -> None:
        tier = _tier(event, temp_tier, 3)
        _confirm(tier, organization_owner_user, version="2000-01-01")
        Organization.objects.update(contact_email_verified=False)

        response = _update(organization_owner_client, tier, name="New", max_tickets_per_user=8)

        assert response.status_code == 200, response.content
        assert response.json()["day_member_notice"]["version"] == "2000-01-01"
        assert DayMemberNoticeConfirmation.objects.count() == 1

    def test_raising_from_one_asks_again(
        self,
        organization_owner_client: Client,
        organization_owner_user: RevelUser,
        event: Event,
        temp_tier: MembershipTier,
    ) -> None:
        tier = _tier(event, temp_tier)
        _confirm(tier, organization_owner_user, version="2000-01-01")

        assert _code(_update(organization_owner_client, tier, max_tickets_per_user=2)) == NOTICE_REQUIRED
        response = _update(organization_owner_client, tier, max_tickets_per_user=2, day_member_notice_version=VERSION)

        assert response.status_code == 200, response.content
        assert response.json()["day_member_notice"]["version"] == VERSION  # the newest
        assert DayMemberNoticeConfirmation.objects.count() == 2

    def test_row_survives_the_tier_and_the_account(
        self, organization: Organization, event: Event, temp_tier: MembershipTier, organization_staff_user: RevelUser
    ) -> None:
        tier = _tier(event, temp_tier, 3, name="Gone")
        row = _confirm(tier, organization_staff_user)
        email = organization_staff_user.email

        delete_ticket_tier(tier)
        organization_staff_user.delete()

        row.refresh_from_db()
        assert (row.tier_id, row.user_id, row.tier_name, row.user_email) == (None, None, "Gone", email)


class TestAdmissionQuestionnaire:
    @pytest.mark.parametrize("on", ["events", "event_series"])
    def test_refuses_a_limit_above_one(
        self,
        organization_owner_client: Client,
        organization: Organization,
        event: Event,
        temp_tier: MembershipTier,
        on: str,
    ) -> None:
        getattr(_questionnaire(organization), on).add(event if on == "events" else event.event_series)
        tier = _tier(event, temp_tier)

        responses = [
            _create(organization_owner_client, event, temp_tier, 3, day_member_notice_version=VERSION),
            _update(organization_owner_client, tier, max_tickets_per_user=3, day_member_notice_version=VERSION),
        ]

        for response in responses:
            assert response.status_code == 400, response.content
            assert list(response.json()["errors"]) == ["max_tickets_per_user"]
        tier.refresh_from_db()
        assert tier.max_tickets_per_user == 1
        assert not TicketTier.objects.filter(name="Day ticket").exists()
        assert not DayMemberNoticeConfirmation.objects.exists()

    @pytest.mark.parametrize(
        "status, kind",
        [
            (Questionnaire.QuestionnaireStatus.DRAFT, OrganizationQuestionnaire.QuestionnaireType.ADMISSION),
            (Questionnaire.QuestionnaireStatus.PUBLISHED, OrganizationQuestionnaire.QuestionnaireType.FEEDBACK),
        ],
    )
    def test_unpublished_and_other_types_do_not_count(
        self,
        organization_owner_client: Client,
        organization: Organization,
        event: Event,
        temp_tier: MembershipTier,
        status: str,
        kind: str,
    ) -> None:
        _questionnaire(organization, status=status, kind=kind).events.add(event)

        response = _create(organization_owner_client, event, temp_tier, 3, day_member_notice_version=VERSION)

        assert response.status_code == 200, response.content

    def test_added_later_stops_others_and_does_not_block_edits(
        self,
        organization_owner_client: Client,
        organization_owner_user: RevelUser,
        organization: Organization,
        event: Event,
        temp_tier: MembershipTier,
    ) -> None:
        tier = _tier(event, temp_tier, 3)
        _confirm(tier, organization_owner_user)
        assert day_members_allowed(tier)

        _questionnaire(organization).events.add(event)

        assert not day_members_allowed(tier)
        # A client sends the stored limit and grant again with each edit.
        response = _update(
            organization_owner_client,
            tier,
            name="New",
            max_tickets_per_user=3,
            grants_membership_tier_id=str(temp_tier.pk),
        )
        assert response.status_code == 200, response.content
        assert _update(organization_owner_client, tier, max_tickets_per_user=4).status_code == 400
        assert _update(organization_owner_client, tier, max_tickets_per_user=1).status_code == 200


def _public_tiers(event: Event) -> tuple[dict[str, bool], list[str]]:
    """``day_members_allowed`` by tier name, and the SQL of the public listing for an anonymous viewer."""
    with CaptureQueriesContext(connection) as queries:
        response = Client().get(reverse("api:tier_list", kwargs={"event_id": event.pk}))
    assert response.status_code == 200, response.content
    return (
        {tier["name"]: tier["day_members_allowed"] for tier in response.json()},
        [query["sql"] for query in queries.captured_queries],
    )


class TestListings:
    def test_day_members_allowed(
        self, organization_owner_user: RevelUser, event: Event, temp_tier: MembershipTier
    ) -> None:
        for name, grant, limit, confirmed in [
            ("yes", temp_tier, 3, True),
            ("unconfirmed", temp_tier, 3, False),
            ("one", temp_tier, 1, True),
            ("no grant", None, 3, True),
        ]:
            tier = _tier(event, grant, limit, name=name)
            if confirmed:
                _confirm(tier, organization_owner_user)

        allowed, _sql = _public_tiers(event)

        assert {name for name, value in allowed.items() if value} == {"yes"}

    @pytest.mark.parametrize("count", [1, 10])
    def test_public_queries(
        self, organization_owner_user: RevelUser, event: Event, temp_tier: MembershipTier, count: int
    ) -> None:
        TicketTier.objects.filter(event=event).delete()
        tiers = [_tier(event, temp_tier, 1, name=f"T{i}") for i in range(count)]
        _public_tiers(event)  # warm the caches
        _allowed, base = _public_tiers(event)
        assert not [sql for sql in base if "daymembernoticeconfirmation" in sql]

        for tier in tiers:
            _confirm(tier, organization_owner_user)
        TicketTier.objects.filter(event=event).update(max_tickets_per_user=3)
        allowed, sql = _public_tiers(event)

        assert all(allowed.values()) and len(allowed) == count
        assert len(sql) - len(base) == 2  # the questionnaire and the confirmations

    @pytest.mark.parametrize("count", [1, 10])
    def test_organizer_list_queries(
        self,
        organization_owner_client: Client,
        organization_owner_user: RevelUser,
        event: Event,
        temp_tier: MembershipTier,
        count: int,
    ) -> None:
        TicketTier.objects.filter(event=event).delete()
        for index in range(count):
            _confirm(_tier(event, temp_tier, 3, name=f"T{index}"), organization_owner_user)
        _tier(event, None, name="none")

        with CaptureQueriesContext(connection) as queries:
            response = organization_owner_client.get(reverse("api:list_ticket_tiers", kwargs={"event_id": event.pk}))

        assert response.status_code == 200, response.content
        notices = {tier["name"]: tier["day_member_notice"] for tier in response.json()["results"]}
        assert notices.pop("none") is None
        assert [notice["version"] for notice in notices.values()] == [VERSION] * count
        assert len([q for q in queries.captured_queries if "daymembernoticeconfirmation" in q["sql"]]) == 1


class TestNoticeRoute:
    def _get(self, client: Client, event: Event) -> t.Any:
        return client.get(reverse("api:get_day_member_notice", kwargs={"event_id": event.pk}))

    def test_owner_reads_the_current_notice(self, organization_owner_client: Client, event: Event) -> None:
        response = self._get(organization_owner_client, event)

        assert response.status_code == 200, response.content
        assert response.json()["version"] == VERSION

    def test_needs_a_session(self, event: Event) -> None:
        assert self._get(Client(), event).status_code == 401

    @pytest.mark.usefixtures("oauth_provider")
    def test_refuses_an_app_token(
        self,
        event: Event,
        organization_owner_user: RevelUser,
        oauth_app: OAuthApplication,  # noqa: F811
    ) -> None:
        organization_owner_user.email_verified = True
        organization_owner_user.save(update_fields=["email_verified"])
        client = Client(HTTP_AUTHORIZATION=f"Bearer {make_token(organization_owner_user, oauth_app, resource=[])}")

        assert self._get(client, event).status_code == 401

    def test_needs_manage_tickets(
        self, organization_staff_client: Client, staff_member: OrganizationStaff, event: Event
    ) -> None:
        staff_member.permissions["default"]["manage_tickets"] = False
        staff_member.save(update_fields=["permissions"])

        assert self._get(organization_staff_client, event).status_code == 403
        staff_member.permissions["default"]["manage_tickets"] = True
        staff_member.save(update_fields=["permissions"])
        assert self._get(organization_staff_client, event).status_code == 200
