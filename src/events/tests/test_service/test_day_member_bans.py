"""The ban check of the persons at the checkout (#2072): who is refused, what a refusal leaves, and its limit."""

# ruff: noqa: F811 - the fixtures of the checkout tests are imported and then named as arguments

import json
import typing as t
from datetime import timedelta
from uuid import uuid4

import pytest
from django.core import mail
from django.core.cache import cache
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from accounts.models import GlobalBan, RevelUser
from events.day_member_errors import DayMemberLimitError, DayMemberRefusedError
from events.models import (
    Blacklist,
    DiscountCode,
    Event,
    Organization,
    OrganizationMember,
    OrganizationStaff,
    SeatHold,
    Ticket,
    TicketDayMember,
    TicketTier,
    Venue,
    VenueSeat,
    VenueSector,
    WhitelistRequest,
)
from events.schema.day_member import DayMemberInput
from events.service import day_member_bans, day_member_check_in
from events.service import day_member_rules as rules
from events.service.batch_ticket_service import BatchTicketService
from events.tests.payment_step_helpers import fake_stripe
from events.tests.test_service.test_day_member_checkout import (  # noqa: F401
    ANN,
    BEN,
    PM,
    MakeTier,
    buy,
    buyer,
    day_type,
    make_tier,
    other,
    own,
    party,
    site,
    written,
)

pytestmark = pytest.mark.django_db

EVIL = "evil@example.org"


@pytest.fixture(autouse=True)
def clean_cache() -> None:
    cache.clear()


def account(email: str, *, verified: bool = True, **fields: t.Any) -> RevelUser:
    return RevelUser.objects.create_user(username=email, email=email, email_verified=verified, **fields)


def entry(organization: Organization, **fields: t.Any) -> Blacklist:
    return Blacklist.objects.create(organization=organization, created_by=organization.owner, **fields)


def member(organization: Organization, user: RevelUser, status: str) -> None:
    OrganizationMember.objects.create(organization=organization, user=user, status=status)


def refused_index(buyer: RevelUser, event: Event, *people: tuple[str, str], **kwargs: t.Any) -> int | None:
    persons = [rules.PersonPosition(uuid4(), i, email, name) for i, (name, email) in enumerate(people)]
    try:
        rules.check_persons(buyer, event, persons, **kwargs)
    except DayMemberRefusedError as error:
        return error.index
    return None


def stopped(buyer: RevelUser, event: Event, email: str = EVIL, name: str = "Ann Other") -> bool:
    return refused_index(buyer, event, (name, email)) is not None


# --- Hard matches ---


def test_blacklisted_address(organization: Organization, buyer: RevelUser, party: Event) -> None:
    entry(organization, email="Evil@Example.org")

    assert stopped(buyer, party)
    assert not stopped(buyer, party, "good@example.org")


@pytest.mark.parametrize("verified", [True, False])
def test_banned_member(organization: Organization, buyer: RevelUser, party: Event, verified: bool) -> None:
    member(organization, account(EVIL, verified=verified), OrganizationMember.MembershipStatus.BANNED)

    assert stopped(buyer, party, "EVIL@example.org".lower()) is verified


@pytest.mark.parametrize("verified", [True, False])
def test_blacklisted_account(organization: Organization, buyer: RevelUser, party: Event, verified: bool) -> None:
    entry(organization, user=account("Evil@example.org", verified=verified))

    assert stopped(buyer, party) is verified


@pytest.mark.parametrize(
    "ban_type,value,email",
    [
        (GlobalBan.BanType.EMAIL, "evil@gmail.com", "e.vil+x@gmail.com"),
        (GlobalBan.BanType.DOMAIN, "bad.example", "anyone@bad.example"),
    ],
)
def test_platform_ban(buyer: RevelUser, party: Event, ban_type: str, value: str, email: str) -> None:
    GlobalBan.objects.create(ban_type=ban_type, value=value)

    assert stopped(buyer, party, email)
    assert not stopped(buyer, party, "good@example.org")


# --- The similar name and the exits ---


def test_similar_name(organization: Organization, buyer: RevelUser, party: Event) -> None:
    entry(organization, first_name="Jonathan", last_name="Smithers")

    assert stopped(buyer, party, name="Jonathan Smithers")
    assert stopped(buyer, party, name="Jonathon Smithers")
    assert not stopped(buyer, party, name="Ada Lovelace")


def _exit(organization: Organization, user: RevelUser, way: str) -> None:
    if way == "member":
        member(organization, user, OrganizationMember.MembershipStatus.ACTIVE)
    elif way == "whitelisted":
        WhitelistRequest.objects.create(organization=organization, user=user, status=WhitelistRequest.Status.APPROVED)
    elif way == "staff":
        OrganizationStaff.objects.create(organization=organization, user=user)


@pytest.mark.parametrize("way", ["member", "whitelisted", "staff"])
@pytest.mark.parametrize("verified", [True, False])
def test_exits_from_the_similar_name(
    organization: Organization, buyer: RevelUser, party: Event, way: str, verified: bool
) -> None:
    entry(organization, first_name="Jonathan", last_name="Smithers")
    _exit(organization, account(EVIL, verified=verified), way)

    assert stopped(buyer, party, name="Jonathan Smithers") is not verified


@pytest.mark.parametrize("way", ["member", "whitelisted"])
def test_an_exit_does_not_save_a_hard_match(
    organization: Organization, buyer: RevelUser, party: Event, way: str
) -> None:
    entry(organization, email=EVIL)
    _exit(organization, account(EVIL), way)

    assert stopped(buyer, party)


@pytest.fixture
def other_club() -> Organization:
    return Organization.objects.create(name="Other Club", slug="other-club", owner=account("other-owner@example.org"))


def test_rows_of_another_organization_stop_nobody(other_club: Organization, buyer: RevelUser, party: Event) -> None:
    entry(other_club, email=EVIL)
    entry(other_club, first_name="Jonathan", last_name="Smithers")
    member(other_club, account("banned@example.org"), OrganizationMember.MembershipStatus.BANNED)

    assert not stopped(buyer, party, name="Jonathan Smithers")
    assert not stopped(buyer, party, "banned@example.org")


@pytest.mark.parametrize("way", ["member", "whitelisted", "staff"])
def test_an_exit_in_another_organization_does_not_count(
    organization: Organization, other_club: Organization, buyer: RevelUser, party: Event, way: str
) -> None:
    entry(organization, first_name="Jonathan", last_name="Smithers")
    _exit(other_club, account(EVIL), way)
    assert stopped(buyer, party, name="Jonathan Smithers")

    entry(organization, email=EVIL)
    assert stopped(buyer, party)


def test_pending_whitelist_request_is_no_exit(organization: Organization, buyer: RevelUser, party: Event) -> None:
    entry(organization, first_name="Jonathan", last_name="Smithers")
    WhitelistRequest.objects.create(organization=organization, user=account(EVIL))

    assert stopped(buyer, party, name="Jonathan Smithers")


def test_owner_is_never_stopped_by_the_organization(organization: Organization, buyer: RevelUser, party: Event) -> None:
    owner = organization.owner
    owner.email_verified = True
    owner.save()
    entry(organization, email=owner.email)
    entry(organization, first_name="Jonathan", last_name="Smithers")

    assert not stopped(buyer, party, owner.email, "Jonathan Smithers")
    GlobalBan.objects.create(ban_type=GlobalBan.BanType.EMAIL, value=owner.email)
    assert stopped(buyer, party, owner.email)


# --- The checkout ---


def test_same_answer_and_first_in_cart_order(organization: Organization, buyer: RevelUser, make_tier: MakeTier) -> None:
    entry(organization, email=EVIL)
    entry(organization, first_name="Jonathan", last_name="Smithers")
    tier = make_tier()
    hard = other(EVIL)
    similar = other(BEN, "Jonathan Smithers")

    answers = []
    for items in ([other(ANN), hard, similar], [other(ANN), similar, hard]):
        with pytest.raises(DayMemberRefusedError) as caught:
            buy(buyer, tier, *items)
        answers.append((str(caught.value), caught.value.code, caught.value.tier_id, caught.value.index))

    assert answers[0] == answers[1]
    assert answers[0][2:] == (tier.pk, 1)


@pytest.mark.parametrize("method", [PM.ONLINE, PM.FREE, PM.OFFLINE])
@pytest.mark.parametrize("guest", [False, True])
def test_a_refusal_writes_nothing(
    organization: Organization, buyer: RevelUser, party: Event, make_tier: MakeTier, method: str, guest: bool
) -> None:
    entry(organization, email=EVIL)
    venue = Venue.objects.create(organization=organization, name="Hall")
    sector = VenueSector.objects.create(venue=venue, name="Floor")
    seats = [VenueSeat.objects.create(sector=sector, label=f"A{n}", row_label="A", number=n) for n in (1, 2)]
    party.venue = venue
    party.save()
    tier = make_tier(method, venue=venue, sector=sector, seat_assignment_mode=TicketTier.SeatAssignmentMode.USER_CHOICE)
    code = DiscountCode.objects.create(
        code="HALF",
        organization=organization,
        discount_type=DiscountCode.DiscountType.PERCENTAGE,
        discount_value=50,
        currency="EUR",
    )
    if guest:
        buyer.guest = True
        buyer.save()
    for seat in seats:
        SeatHold.objects.create(
            event=party,
            seat=seat,
            user=buyer,
            acquired_at=timezone.now(),
            expires_at=timezone.now() + timedelta(minutes=5),
        )
    before = written(tier)
    service = BatchTicketService(party, tier, buyer, discount_code=code, unconfirmed_guest=guest)

    with fake_stripe() as stripe_calls, pytest.raises(DayMemberRefusedError):
        service.create_batch([own(seat_id=seats[0].pk), other(EVIL, seat_id=seats[1].pk)])

    assert written(tier) == before
    assert SeatHold.objects.count() == 2
    code.refresh_from_db()
    assert code.times_used == 0
    assert not stripe_calls.create.called
    assert not mail.outbox


def test_entry_added_after_the_purchase(organization: Organization, buyer: RevelUser, make_tier: MakeTier) -> None:
    tier = make_tier()
    buy(buyer, tier, other(EVIL))
    entry(organization, email=EVIL)

    ticket = Ticket.objects.get()
    view = day_member_check_in.door_view(ticket, organization)

    assert ticket.status == Ticket.TicketStatus.ACTIVE
    assert TicketDayMember.objects.get().email == EVIL
    assert view is not None and view.banned


# --- Queries ---


def _query_count(buyer: RevelUser, event: Event, people: int) -> int:
    with CaptureQueriesContext(connection) as queries:
        day_member_bans.first_refused_within_limit(
            buyer, event.organization, [(f"P {i}", f"p{i}@example.org") for i in range(people)], anonymous=False
        )
    return len(queries)


def test_constant_queries(organization: Organization, buyer: RevelUser, party: Event) -> None:
    entry(organization, first_name="Jonathan", last_name="Smithers")
    organization.owner  # noqa: B018 - loaded by both runs
    none = _query_count(buyer, party, 1)
    for i in range(10):
        user = account(f"p{i}@example.org")
        member(organization, user, OrganizationMember.MembershipStatus.ACTIVE)
    entry(organization, email="p3@example.org")

    assert _query_count(buyer, party, 1) == none
    assert _query_count(buyer, party, 10) == none


def test_no_query_without_a_person(buyer: RevelUser, party: Event) -> None:
    with CaptureQueriesContext(connection) as queries:
        rules.check_persons(buyer, party, [])

    assert not queries.captured_queries


# --- The limit ---


def test_limit_of_refusals_per_buyer(
    organization: Organization, buyer: RevelUser, make_tier: MakeTier, settings: t.Any
) -> None:
    settings.DAY_MEMBER_MAX_REFUSALS_DAILY = 2
    entry(organization, email=EVIL)
    tier = make_tier()
    buy(buyer, tier, other(ANN))  # a valid cart takes no place
    for _ in range(2):
        with pytest.raises(DayMemberRefusedError):
            buy(buyer, tier, other(EVIL))  # the checkout rolls back, the count stays

    for email in (BEN, EVIL, BEN):
        with CaptureQueriesContext(connection) as queries, pytest.raises(DayMemberLimitError) as caught:
            buy(buyer, tier, other(email))
        assert (str(caught.value), caught.value.index) == (str(DayMemberLimitError()), None)
        assert "blacklist" not in " ".join(q["sql"] for q in queries.captured_queries).lower()
    buy(buyer, tier, own())  # a cart without a person is not limited
    # A "+tag" is the same buyer.
    buyer.email = buyer.email.replace("@", "+x@")
    buyer.save()
    with pytest.raises(DayMemberLimitError):
        buy(buyer, tier, other(BEN))


def test_limit_per_client_address(organization: Organization, party: Event, settings: t.Any) -> None:
    settings.DAY_MEMBER_MAX_REFUSALS_DAILY = 1
    entry(organization, email=EVIL)
    first, second, third = (account(f"g{n}@example.net", guest=True) for n in range(3))

    with day_member_bans.from_client("203.0.113.7"):
        assert refused_index(first, party, ("A B", EVIL), unconfirmed_guest=True) == 0
        with pytest.raises(DayMemberLimitError):
            refused_index(second, party, ("A B", BEN), unconfirmed_guest=True)
        # A buyer who proved their address is counted on the address alone.
        assert refused_index(third, party, ("A B", BEN)) is None
    with day_member_bans.from_client("203.0.113.8"):
        assert refused_index(second, party, ("A B", BEN), unconfirmed_guest=True) is None


def test_anonymous_refusals_do_not_use_up_the_tries_of_the_owner_of_the_address(
    organization: Organization, buyer: RevelUser, party: Event, settings: t.Any
) -> None:
    settings.DAY_MEMBER_MAX_REFUSALS_DAILY = 1
    entry(organization, email=EVIL)
    typed = account(buyer.email.replace("@", "+a@"), guest=True)
    assert refused_index(typed, party, ("A B", EVIL), unconfirmed_guest=True) == 0

    assert refused_index(buyer, party, ("A B", BEN)) is None


def test_a_stranger_does_not_use_up_the_tries_of_a_guest(
    organization: Organization, party: Event, settings: t.Any
) -> None:
    settings.DAY_MEMBER_MAX_REFUSALS_DAILY = 1
    entry(organization, email=EVIL)
    guest = account("g@example.net", guest=True)
    with day_member_bans.from_client("203.0.113.7"):
        assert refused_index(guest, party, ("A B", EVIL), unconfirmed_guest=True) == 0

    with day_member_bans.from_client("203.0.113.8"):
        assert refused_index(guest, party, ("A B", BEN), unconfirmed_guest=True) is None


def test_one_ipv6_network_is_one_client(organization: Organization, party: Event, settings: t.Any) -> None:
    settings.DAY_MEMBER_MAX_REFUSALS_DAILY = 1
    entry(organization, email=EVIL)
    first, second = (account(f"g{n}@example.net", guest=True) for n in range(2))

    with day_member_bans.from_client("2001:db8:1:2::1"):
        assert refused_index(first, party, ("A B", EVIL), unconfirmed_guest=True) == 0
    with day_member_bans.from_client("2001:db8:1:2:ffff::9"), pytest.raises(DayMemberLimitError):
        refused_index(second, party, ("A B", BEN), unconfirmed_guest=True)
    with day_member_bans.from_client("2001:db8:1:3::1"):
        assert refused_index(second, party, ("A B", BEN), unconfirmed_guest=True) is None


# --- The guest routes ---


def _guest_checkout(party: Event, tier: TicketTier, buyer_email: str, person: str) -> t.Any:
    body = {
        "email": buyer_email,
        "first_name": "Gustav",
        "last_name": "Guest",
        "items": [
            {
                "tier_id": str(tier.pk),
                "tickets": [{"day_member": DayMemberInput(full_name="Ann Other", email=person).model_dump()}],
            }
        ],
    }
    url = reverse("api:guest_multi_tier_checkout", kwargs={"event_id": party.pk})
    return Client().post(url, data=json.dumps(body), content_type="application/json", HTTP_X_REAL_IP="203.0.113.9")


def test_guest_request_and_confirmation(
    organization: Organization,
    party: Event,
    make_tier: MakeTier,
    settings: t.Any,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    settings.DAY_MEMBER_MAX_REFUSALS_DAILY = 2
    party.can_attend_without_login = True
    party.save()
    tier = make_tier()
    with django_capture_on_commit_callbacks(execute=True):
        waiting = _guest_checkout(party, tier, "g1@example.net", ANN)
    assert waiting.status_code == 200, waiting.content
    token = str(mail.outbox[-1].body).split("confirm-action?token=")[1].split()[0]

    entry(organization, email=ANN)
    confirmed = Client().post(
        reverse("api:confirm_guest_action"), data=json.dumps({"token": token}), content_type="application/json"
    )
    requested = _guest_checkout(party, tier, "g2@example.net", ANN)
    # One refusal at the request is counted on the client address, the one at the confirmation is not.
    again = _guest_checkout(party, tier, "g3@example.net", ANN)
    limited = _guest_checkout(party, tier, "g4@example.net", BEN)

    for response in (confirmed, requested, again):
        assert response.status_code == 400, response.content
        assert response.json() == confirmed.json()
    assert confirmed.json()["code"] == "day_member_refused"
    assert (limited.status_code, limited.json()["code"]) == (429, "day_member_limit")
    assert not Ticket.objects.exists()
    assert not RevelUser.objects.filter(email="g2@example.net").exists()


def test_guest_refusals_for_a_similar_name_look_the_same_and_count(
    organization: Organization, party: Event, make_tier: MakeTier, settings: t.Any
) -> None:
    settings.DAY_MEMBER_MAX_REFUSALS_DAILY = 2
    party.can_attend_without_login = True
    party.save()
    tier = make_tier()
    entry(organization, email=EVIL)
    hard = _guest_checkout(party, tier, "g1@example.net", EVIL)
    entry(organization, first_name="Ann", last_name="Other")

    similar = _guest_checkout(party, tier, "g2@example.net", BEN)  # a new buyer address for each try
    limited = _guest_checkout(party, tier, "g3@example.net", BEN)

    assert (hard.status_code, hard.json()["code"]) == (400, "day_member_refused")
    assert (similar.status_code, similar.json()) == (hard.status_code, hard.json())
    assert (limited.status_code, limited.json()["code"]) == (429, "day_member_limit")


def test_account_checkout_route(
    organization: Organization, buyer: RevelUser, party: Event, make_tier: MakeTier
) -> None:
    from ninja_jwt.tokens import RefreshToken

    entry(organization, email=EVIL)
    tier = make_tier()
    client = Client(HTTP_AUTHORIZATION=f"Bearer {RefreshToken.for_user(buyer).access_token}")  # type: ignore[attr-defined]
    body = {"items": [{"tier_id": str(tier.pk), "tickets": [{"day_member": {"full_name": "A B", "email": EVIL}}]}]}

    response = client.post(
        reverse("api:multi_tier_checkout", kwargs={"event_id": party.pk}),
        data=json.dumps(body),
        content_type="application/json",
    )

    assert response.status_code == 400, response.content
    assert (response.json()["code"], response.json()["index"]) == ("day_member_refused", 0)
    assert not Ticket.objects.exists()
