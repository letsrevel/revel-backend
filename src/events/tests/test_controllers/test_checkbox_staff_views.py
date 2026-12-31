"""What staff, the member register and OAuth apps read of the checkbox answers (#2071)."""

import typing as t
from datetime import timedelta
from decimal import Decimal

import pytest
from django.db import connection
from django.test.client import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from ninja_jwt.tokens import RefreshToken

from accounts.models import RevelUser
from conftest import RevelUserFactory
from events.models import (
    CheckboxAcceptance,
    Event,
    EventRSVP,
    MembershipRecord,
    MembershipSubscription,
    MembershipSubscriptionPlan,
    MembershipTier,
    Organization,
    OrganizationUserNote,
    Ticket,
    TicketTier,
    VenueSeat,
)
from events.service import checkbox_service
from events.service.export.member_register_export import _build_workbook, start_member_register_export
from events.service.seating import box_office
from mcp_server import tools as mcp_tools
from mcp_server.tests.conftest import make_token
from oauth.models import OAuthApplication
from oauth.tests.conftest import oauth_app, oauth_provider, rsa_private_key_pem  # noqa: F401  (fixtures)

pytestmark = pytest.mark.django_db

RULES = "I accept the rules."
PHOTOS = "Send me the photos."
OWN = "I am a student."
OTHER = "I bring my own cup."
ANSWERED_AT = timezone.now().replace(microsecond=0) - timedelta(days=1)

# The JSON text columns: no list may load them.
TEXT_COLUMNS = ('"answers"', '"checkboxes"', '"accepted_checkboxes"')


def _box(text: str, required: bool = True) -> dict[str, t.Any]:
    return {"text": text, "required": required}


def _answers(event: Event, *entries: tuple[str, TicketTier | None, bool]) -> list[t.Any]:
    return [
        {
            "scope": "event" if tier is None else "tier",
            "event_id": str(event.pk),
            "tier_id": None if tier is None else str(tier.pk),
            "tier_name": "" if tier is None else tier.name,
            "text": text,
            "required": text != PHOTOS,
            "accepted": accepted,
        }
        for text, tier, accepted in entries
    ]


def _shown(scope: str, tier_name: str, text: str, required: bool, accepted: bool) -> dict[str, t.Any]:
    return {"scope": scope, "tier_name": tier_name, "text": text, "required": required, "accepted": accepted}


@pytest.fixture
def tier(event: Event) -> TicketTier:
    return TicketTier.objects.create(event=event, name="Student", price=Decimal("5"), checkboxes=[_box(OWN)])


@pytest.fixture
def other_tier(event: Event) -> TicketTier:
    return TicketTier.objects.create(event=event, name="Eco", price=Decimal("5"), checkboxes=[_box(OTHER)])


def _ticket(event: Event, tier: TicketTier, user: RevelUser, row: CheckboxAcceptance | None = None) -> Ticket:
    return Ticket.objects.create(
        event=event,
        tier=tier,
        user=user,
        guest_name="G",
        status=Ticket.TicketStatus.ACTIVE,
        checkbox_acceptance=row,
    )


@pytest.fixture
def answered_ticket(event: Event, tier: TicketTier, other_tier: TicketTier, public_user: RevelUser) -> Ticket:
    """One purchase of two tiers; the ticket is of ``tier``."""
    row = checkbox_service.record_acceptance(
        public_user,
        _answers(event, (RULES, None, True), (PHOTOS, None, False), (OWN, tier, True), (OTHER, other_tier, True)),
        event=event,
        answered_at=ANSWERED_AT,
    )
    return _ticket(event, tier, public_user, row)


def _rsvp(event: Event, user: RevelUser, answered: bool = True) -> EventRSVP:
    rsvp = EventRSVP.objects.create(event=event, user=user, status=EventRSVP.RsvpStatus.YES)
    if answered:
        for text, when in (("An old text.", ANSWERED_AT - timedelta(days=1)), (RULES, ANSWERED_AT)):
            checkbox_service.record_acceptance(
                user, _answers(event, (text, None, True)), event=event, rsvp=rsvp, answered_at=when
            )
    return rsvp


def _get(client: Client, name: str, **kwargs: t.Any) -> t.Any:
    response = client.get(reverse(f"api:{name}", kwargs=kwargs))
    assert response.status_code == 200, response.content
    return response.json()


def _app_client(user: RevelUser, app: OAuthApplication) -> Client:
    user.email_verified = True
    user.save(update_fields=["email_verified"])
    return Client(HTTP_AUTHORIZATION=f"Bearer {make_token(user, app, resource=[])}")


# ---- single ticket and single RSVP ----


def test_single_ticket_shows_the_event_boxes_and_its_own_tier(
    organization_owner_client: Client, event: Event, answered_ticket: Ticket
) -> None:
    data = _get(organization_owner_client, "get_ticket", event_id=event.pk, ticket_id=answered_ticket.pk)

    assert data["checkbox_answers"] == [
        _shown("event", "", RULES, True, True),
        _shown("event", "", PHOTOS, False, False),
        _shown("tier", "Student", OWN, True, True),
    ]
    assert data["checkbox_answered_at"].startswith(ANSWERED_AT.strftime("%Y-%m-%dT%H:%M:%S"))
    assert data["has_checkbox_answers"] is True


def test_single_rsvp_shows_the_newest_answers(
    organization_owner_client: Client, event: Event, public_user: RevelUser
) -> None:
    rsvp = _rsvp(event, public_user)

    data = _get(organization_owner_client, "get_rsvp", event_id=event.pk, rsvp_id=rsvp.pk)

    assert data["checkbox_answers"] == [_shown("event", "", RULES, True, True)]
    assert data["checkbox_answered_at"].startswith(ANSWERED_AT.strftime("%Y-%m-%dT%H:%M:%S"))
    assert data["has_checkbox_answers"] is True


def test_rsvp_changed_to_no_keeps_its_answers(
    organization_owner_client: Client, event: Event, public_user: RevelUser
) -> None:
    rsvp = _rsvp(event, public_user)
    url = reverse("api:update_rsvp", kwargs={"event_id": event.pk, "rsvp_id": rsvp.pk})

    response = organization_owner_client.put(url, data={"status": "no"}, content_type="application/json")

    assert response.status_code == 200, response.content
    assert response.json()["has_checkbox_answers"] is True
    assert "checkbox_answers" not in response.json()
    data = _get(organization_owner_client, "get_rsvp", event_id=event.pk, rsvp_id=rsvp.pk)
    assert [a["text"] for a in data["checkbox_answers"]] == [RULES]


def test_staff_rsvp_has_no_answers(
    organization_owner_client: Client, event: Event, public_user: RevelUser, tier: TicketTier
) -> None:
    Event.objects.filter(pk=event.pk).update(checkboxes=[_box(RULES)])
    _ticket(event, tier, public_user)  # the account is known to the organization
    url = reverse("api:create_rsvp", kwargs={"event_id": event.pk})

    response = organization_owner_client.post(
        url, data={"user_id": str(public_user.pk), "status": "yes"}, content_type="application/json"
    )

    assert response.status_code == 200, response.content
    assert response.json()["has_checkbox_answers"] is False
    data = _get(organization_owner_client, "get_rsvp", event_id=event.pk, rsvp_id=EventRSVP.objects.get().pk)
    assert data["checkbox_answers"] == [] and data["checkbox_answered_at"] is None


def test_staff_issued_ticket_has_no_answers(
    organization_owner_client: Client,
    seated_event: tuple[Event, list[VenueSeat]],
    public_user: RevelUser,
) -> None:
    event, seats = seated_event
    Event.objects.filter(pk=event.pk).update(checkboxes=[_box(RULES)])
    event.refresh_from_db()
    tier = TicketTier.objects.create(
        event=event,
        name="Seated",
        price=Decimal("0"),
        payment_method=TicketTier.PaymentMethod.FREE,
        venue=event.venue,
        sector=seats[0].sector,
        seat_assignment_mode=TicketTier.SeatAssignmentMode.USER_CHOICE,
        checkboxes=[_box(OWN)],
    )

    ticket = box_office.sell(
        event, tier, seat_id=seats[0].pk, payment_method=TicketTier.PaymentMethod.FREE, recipient=public_user
    )

    data = _get(organization_owner_client, "get_ticket", event_id=event.pk, ticket_id=ticket.pk)
    assert (data["has_checkbox_answers"], data["checkbox_answers"], data["checkbox_answered_at"]) == (False, [], None)


@pytest.mark.usefixtures("oauth_provider")
def test_app_token_reads_the_flag_and_no_answers(
    event: Event,
    answered_ticket: Ticket,
    member_user: RevelUser,
    organization_owner_user: RevelUser,
    oauth_app: OAuthApplication,  # noqa: F811
) -> None:
    client = _app_client(organization_owner_user, oauth_app)
    rsvp = _rsvp(event, member_user)

    ticket = _get(client, "get_ticket", event_id=event.pk, ticket_id=answered_ticket.pk)
    reply = _get(client, "get_rsvp", event_id=event.pk, rsvp_id=rsvp.pk)

    for data in (ticket, reply):
        assert data["checkbox_answers"] is None and data["checkbox_answered_at"] is None
        assert data["has_checkbox_answers"] is True
        assert RULES not in str(data["checkbox_answers"])


def test_the_single_routes_are_not_mcp_tools() -> None:
    url_names = {tool.url_name for tool in mcp_tools.TOOLS}
    assert "list_ticket_tiers" in url_names  # the names are url names
    assert not url_names & {"get_ticket", "get_rsvp", "get_member_register_record"}


# ---- the lists ----


@pytest.mark.parametrize("name,table", [("list_tickets", "events_ticket"), ("list_rsvps", "events_eventrsvp")])
def test_lists_flag_the_rows_and_load_no_text(
    organization_owner_client: Client,
    event: Event,
    tier: TicketTier,
    revel_user_factory: RevelUserFactory,
    name: str,
    table: str,
) -> None:
    Event.objects.filter(pk=event.pk).update(checkboxes=[_box(RULES)])

    def add(answered: bool) -> str:
        user = revel_user_factory()
        if name == "list_rsvps":
            return str(_rsvp(event, user, answered).pk)
        row = None
        if answered:
            row = checkbox_service.record_acceptance(user, _answers(event, (RULES, None, True)), event=event)
        return str(_ticket(event, tier, user, row).pk)

    def read() -> tuple[dict[str, bool], list[str]]:
        with CaptureQueriesContext(connection) as queries:
            rows = _get(organization_owner_client, name, event_id=event.pk)["results"]
        assert all("checkbox_answers" not in row for row in rows)
        return {row["id"]: row["has_checkbox_answers"] for row in rows}, [q["sql"] for q in queries.captured_queries]

    first = add(True)
    flags, one = read()
    assert flags == {first: True}
    plain, third = add(False), add(True)
    flags, three = read()

    assert flags == {first: True, plain: False, third: True}
    assert len(three) == len(one)
    # The event of the path is loaded in full by the permission check; the rows are not.
    listing = [sql for sql in three if f'FROM "{table}"' in sql]
    assert listing
    assert not [column for column in TEXT_COLUMNS for sql in listing if column in sql]


# ---- the member register ----


@pytest.fixture
def record(organization: Organization) -> MembershipRecord:
    """An entry with a copy that has a later key, and one entry without a time."""
    day = MembershipTier.objects.create(organization=organization, name="Day", kind=MembershipTier.Kind.TEMPORARY)
    base = {"scope": "event", "tier_name": "", "required": True, "accepted": True, "event_id": "x", "tier_id": None}
    return MembershipRecord.objects.create(
        organization=organization,
        full_name="Dana Day",
        kind=MembershipRecord.Kind.TEMPORARY,
        source=MembershipRecord.Source.TICKET,
        tier=day,
        tier_name=day.name,
        valid_from=timezone.now(),
        valid_until=timezone.now() + timedelta(hours=1),
        accepted_checkboxes=[
            {**base, "text": RULES, "answered_at": ANSWERED_AT.isoformat(), "accepted_via": "check_in", "later_key": 1},
            {**base, "text": PHOTOS},
        ],
    )


def test_single_register_entry_shows_the_copy(
    organization_owner_client: Client, organization: Organization, record: MembershipRecord
) -> None:
    data = _get(organization_owner_client, "get_member_register_record", slug=organization.slug, record_id=record.pk)

    first, second = data["accepted_checkboxes"]
    assert first["answered_at"].startswith(ANSWERED_AT.strftime("%Y-%m-%dT%H:%M:%S"))
    shown = {k: v for k, v in first.items() if k != "answered_at"}
    assert shown == {**_shown("event", "", RULES, True, True), "accepted_via": "check_in"}
    assert second == {**_shown("event", "", PHOTOS, True, True), "answered_at": None, "accepted_via": None}


@pytest.mark.parametrize("name", ["list_member_register", "list_member_register_possible_duplicates", "export"])
def test_register_lists_and_export_do_not_load_the_copy(
    organization_owner_client: Client,
    organization: Organization,
    organization_owner_user: RevelUser,
    record: MembershipRecord,
    name: str,
) -> None:
    export = start_member_register_export(organization, organization_owner_user, None, False)
    with CaptureQueriesContext(connection) as queries:
        if name == "export":
            _build_workbook(export)
        else:
            _get(organization_owner_client, name, slug=organization.slug)
    sql = [q["sql"] for q in queries.captured_queries if 'FROM "events_membershiprecord"' in q["sql"]]
    assert sql
    assert not [s for s in sql if '"accepted_checkboxes"' in s]


@pytest.mark.usefixtures("oauth_provider")
def test_register_entry_refuses_app_tokens(
    organization: Organization,
    organization_owner_user: RevelUser,
    record: MembershipRecord,
    oauth_app: OAuthApplication,  # noqa: F811
) -> None:
    url = reverse("api:get_member_register_record", kwargs={"slug": organization.slug, "record_id": record.pk})

    response = _app_client(organization_owner_user, oauth_app).get(url)

    assert response.status_code == 401
    token = RefreshToken.for_user(organization_owner_user).access_token  # type: ignore[attr-defined]
    assert Client(HTTP_AUTHORIZATION=f"Bearer {token}").get(url).status_code == 200


@pytest.mark.parametrize(
    "name", ["list_subscriptions", "membershiprecord", "membershipsubscription", "organizationusernote"]
)
def test_joined_and_admin_lists_do_not_load_the_copy(
    organization_owner_client: Client,
    organization: Organization,
    organization_owner_user: RevelUser,
    record: MembershipRecord,
    name: str,
    settings: t.Any,
) -> None:
    storage = {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"}
    settings.STORAGES = {**settings.STORAGES, "staticfiles": storage}  # no manifest in tests
    plan = MembershipSubscriptionPlan.objects.create(
        tier=MembershipTier.objects.create(organization=organization, name="Paid"),
        name="Monthly",
        price=Decimal("5"),
        currency="EUR",
        period_count=1,
        period_unit="month",
    )
    MembershipSubscription.objects.create(organization=organization, record=record, plan=plan)
    OrganizationUserNote.objects.create(organization=organization, record=record, body="Note")
    if name == "list_subscriptions":
        client, url = organization_owner_client, reverse(f"api:{name}", kwargs={"slug": organization.slug})
    else:
        organization_owner_user.is_staff = organization_owner_user.is_superuser = True
        organization_owner_user.save()
        client, url = Client(), reverse(f"admin:events_{name}_changelist")
        client.force_login(organization_owner_user)

    with CaptureQueriesContext(connection) as queries:
        response = client.get(url)

    assert response.status_code == 200
    sql = [q["sql"] for q in queries.captured_queries if '"events_membershiprecord"."full_name"' in q["sql"]]
    assert sql
    assert not [s for s in sql if '"accepted_checkboxes"' in s]
