"""The checkout route with tickets for other people (#2072): the answers of the API."""

import typing as t

import pytest
from django.urls import reverse
from django.utils import timezone

from accounts.models import RevelUser
from events.models import (
    MembershipRecord,
    MembershipTier,
    Organization,
    OrganizationQuestionnaire,
    Ticket,
    TicketDayMember,
    TicketTier,
)
from events.service import day_member_copy, day_member_notice
from events.tests.payment_step_helpers import client_for, make_event, make_person, post_json
from questionnaires.models import Questionnaire, QuestionnaireSubmission

pytestmark = pytest.mark.django_db


@pytest.fixture
def buyer() -> RevelUser:
    return make_person("bruno")


@pytest.fixture
def tier(organization: Organization) -> TicketTier:
    Organization.objects.filter(pk=organization.pk).update(visibility=Organization.Visibility.PUBLIC)
    organization.refresh_from_db()
    day = MembershipTier.objects.create(organization=organization, name="Day", kind=MembershipTier.Kind.TEMPORARY)
    tier = TicketTier.objects.create(
        event=make_event(organization, max_tickets_per_user=None),
        name="Day ticket",
        payment_method=TicketTier.PaymentMethod.FREE,
        grants_membership_tier=day,
        max_tickets_per_user=5,
    )
    day_member_notice.confirm_for_tier(tier, organization.owner, day_member_copy.NOTICE_VERSION)
    return tier


def _person(email: str) -> dict[str, t.Any]:
    return {"day_member": {"full_name": "Ann Other", "email": email}}


def _checkout(buyer: RevelUser, tier: TicketTier, *tickets: dict[str, t.Any]) -> t.Any:
    payload = {"items": [{"tier_id": str(tier.pk), "tickets": list(tickets)}]}
    return post_json(client_for(buyer), "multi_tier_checkout", payload, event_id=tier.event_id)


def test_bought_for_another_person(buyer: RevelUser, tier: TicketTier) -> None:
    response = _checkout(buyer, tier, {}, _person("ann@example.org"))

    assert response.status_code == 200, response.content
    people = [ticket["day_member"] for ticket in response.json()["tickets"]]
    assert sorted(p["email"] for p in people if p) == ["ann@example.org"]
    assert len(people) == 2
    assert TicketDayMember.objects.get().ticket.guest_name == ""


def test_holder_name_with_a_person_is_422(buyer: RevelUser, tier: TicketTier) -> None:
    response = _checkout(buyer, tier, {"guest_name": "Ann", **_person("ann@example.org")})

    assert response.status_code == 422
    assert "holder name" in response.content.decode()
    assert not Ticket.objects.exists()


@pytest.mark.parametrize(
    ("tickets", "status", "code", "index"),
    [
        ([{}, {}], 400, "day_member_required", 1),
        ([{}, _person("bruno@example.com")], 400, "day_member_is_buyer", 1),
        ([_person("a@example.org"), _person("a@example.org")], 400, "day_member_duplicate", 1),
    ],
)
def test_refusals(
    buyer: RevelUser, tier: TicketTier, tickets: list[dict[str, t.Any]], status: int, code: str, index: int
) -> None:
    response = _checkout(buyer, tier, *tickets)

    assert response.status_code == status, response.content
    body = response.json()
    assert (body["code"], body["tier_id"], body["index"]) == (code, str(tier.pk), index)
    assert not Ticket.objects.exists()


def test_tier_without_persons_is_not_allowed(buyer: RevelUser, tier: TicketTier) -> None:
    TicketTier.objects.filter(pk=tier.pk).update(max_tickets_per_user=1)

    response = _checkout(buyer, tier, _person("ann@example.org"))

    assert response.status_code == 400
    assert response.json()["code"] == "day_member_not_allowed"


def test_limit_is_429(buyer: RevelUser, tier: TicketTier, settings: t.Any) -> None:
    settings.DAY_MEMBER_MAX_PERSONS_PER_BUYER_DAILY = 0

    response = _checkout(buyer, tier, _person("ann@example.org"))

    assert response.status_code == 429
    assert (response.json()["code"], response.json()["index"]) == ("day_member_limit", None)


def test_with_an_admission_questionnaire_only_the_buyer_answers(
    buyer: RevelUser, tier: TicketTier, django_capture_on_commit_callbacks: t.Any
) -> None:
    """The organizer sets the limit, the buyer answers, and the others get their entry at the check-in."""
    event, owner = tier.event, tier.event.organization.owner
    Organization.objects.filter(pk=event.organization_id).update(
        contact_email="board@club.example.org", contact_email_verified=True
    )
    questionnaire = Questionnaire.objects.create(name="Rules", status=Questionnaire.QuestionnaireStatus.PUBLISHED)
    OrganizationQuestionnaire.objects.create(
        organization=event.organization,
        questionnaire=questionnaire,
        requires_evaluation=False,
        questionnaire_type=OrganizationQuestionnaire.QuestionnaireType.ADMISSION,
    ).events.add(event)
    raised = client_for(owner).put(
        reverse("api:update_ticket_tier", kwargs={"event_id": event.pk, "tier_id": tier.pk}),
        {"max_tickets_per_user": 6},
        content_type="application/json",
    )
    assert raised.status_code == 200, raised.content
    cart: list[dict[str, t.Any]] = [{}, _person("ann@example.org"), _person("ben@example.org")]
    assert _checkout(buyer, tier, *cart).status_code == 400  # the buyer did not answer yet
    submission = QuestionnaireSubmission.objects.create(
        questionnaire=questionnaire,
        user=buyer,
        status=QuestionnaireSubmission.QuestionnaireSubmissionStatus.READY,
        submitted_at=timezone.now(),
    )

    with django_capture_on_commit_callbacks(execute=True):
        assert _checkout(buyer, tier, *cart).status_code == 200

    own = MembershipRecord.objects.get()
    assert (own.user, own.questionnaire_submission) == (buyer, submission)
    for row in TicketDayMember.objects.all():
        done = post_json(
            client_for(owner), "check_in_ticket", {"force": True}, event_id=event.pk, code=f"guest:{row.code}"
        )
        assert done.status_code == 200, done.content
    others = MembershipRecord.objects.filter(user=None)
    assert sorted(others.values_list("email", flat=True)) == ["ann@example.org", "ben@example.org"]
    assert {(o.acceptance_method, o.questionnaire_submission, o.questionnaire_name) for o in others} == {
        ("check_in", None, "")
    }


@pytest.mark.parametrize("route", ["confirm_ticket_payment", "unconfirm_ticket_payment"])
def test_staff_answers_have_no_email_of_the_person(buyer: RevelUser, tier: TicketTier, route: str) -> None:
    TicketTier.objects.filter(pk=tier.pk).update(payment_method=TicketTier.PaymentMethod.OFFLINE)
    assert _checkout(buyer, tier, _person("ann@example.org")).status_code == 200
    ticket = Ticket.objects.get()
    if route == "unconfirm_ticket_payment":
        Ticket.objects.filter(pk=ticket.pk).update(status=Ticket.TicketStatus.ACTIVE)
    owner = client_for(tier.event.organization.owner)

    response = post_json(owner, route, {}, event_id=tier.event_id, ticket_id=ticket.pk)

    assert response.status_code == 200, response.content
    assert response.json()["day_member"] == {"state": "waiting", "full_name": "Ann Other"}
    assert "ann@example.org" not in response.content.decode()
