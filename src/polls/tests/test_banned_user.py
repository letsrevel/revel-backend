"""Polls refuse users who are banned or blacklisted in the organization (detail, results, vote, withdraw)."""

import typing as t

import pytest
from django.test.client import Client
from django.utils import timezone
from ninja_jwt.tokens import RefreshToken

from accounts.models import RevelUser
from events.models import Blacklist, OrganizationMember
from events.models.event import Event
from events.models.mixins import ResourceVisibility
from events.models.organization import Organization
from events.models.ticket import Ticket, TicketTier
from polls.models import Poll
from polls.service import eligibility
from questionnaires.models import (
    MultipleChoiceOption,
    MultipleChoiceQuestion,
    Questionnaire,
    QuestionnaireSubmission,
)

pytestmark = pytest.mark.django_db


def _client(user: RevelUser) -> Client:
    refresh = RefreshToken.for_user(user)
    return Client(HTTP_AUTHORIZATION=f"Bearer {str(refresh.access_token)}")  # type: ignore[attr-defined]


@pytest.fixture
def poll_parts(
    organization: Organization, event: Event
) -> tuple[Poll, MultipleChoiceQuestion, list[MultipleChoiceOption]]:
    """An OPEN ATTENDEES_ONLY poll on the event with public results and changeable votes."""
    q = Questionnaire.objects.create(name="q")
    mcq = MultipleChoiceQuestion.objects.create(questionnaire=q, question="?")
    options = [MultipleChoiceOption.objects.create(question=mcq, option=f"o-{i}") for i in range(2)]
    poll = Poll.objects.create(
        organization=organization,
        questionnaire=q,
        event=event,
        vote_visibility=ResourceVisibility.ATTENDEES_ONLY,
        result_visibility=ResourceVisibility.PUBLIC,
        result_timing=Poll.PollResultTiming.AFTER_CLOSE,
        allow_vote_changes=True,
        status=Poll.PollStatus.OPEN,
        opened_at=timezone.now(),
    )
    return poll, mcq, options


@pytest.fixture
def attendee(revel_user_factory: t.Any, event: Event) -> RevelUser:
    """A user holding an active ticket for the event."""
    user: RevelUser = revel_user_factory()
    tier = TicketTier.objects.create(event=event, name="General")
    Ticket.objects.create(event=event, tier=tier, user=user, status=Ticket.TicketStatus.ACTIVE)
    return user


def _ban(organization: Organization, user: RevelUser) -> None:
    OrganizationMember.objects.create(
        organization=organization, user=user, status=OrganizationMember.MembershipStatus.BANNED
    )


def _blacklist(organization: Organization, user: RevelUser) -> None:
    Blacklist.objects.create(organization=organization, user=user, created_by=organization.owner)


def _vote_payload(mcq: MultipleChoiceQuestion, option: MultipleChoiceOption) -> dict[str, t.Any]:
    return {
        "mc_answers": [{"question_id": str(mcq.id), "option_ids": [str(option.id)]}],
        "free_text_answers": [],
        "file_upload_answers": [],
    }


def test_attendee_can_vote_before_ban(
    attendee: RevelUser, poll_parts: tuple[Poll, MultipleChoiceQuestion, list[MultipleChoiceOption]]
) -> None:
    """Baseline: the ticket holder is eligible when not banned."""
    poll, mcq, options = poll_parts
    response = _client(attendee).post(
        f"/api/polls/{poll.id}/vote", data=_vote_payload(mcq, options[0]), content_type="application/json"
    )
    assert response.status_code == 200


def test_banned_attendee_cannot_vote(
    organization: Organization,
    attendee: RevelUser,
    poll_parts: tuple[Poll, MultipleChoiceQuestion, list[MultipleChoiceOption]],
) -> None:
    poll, mcq, options = poll_parts
    _ban(organization, attendee)
    response = _client(attendee).post(
        f"/api/polls/{poll.id}/vote", data=_vote_payload(mcq, options[0]), content_type="application/json"
    )
    assert response.status_code == 403
    assert not QuestionnaireSubmission.objects.filter(user=attendee, questionnaire=poll.questionnaire).exists()


def test_blacklisted_attendee_cannot_vote(
    organization: Organization,
    attendee: RevelUser,
    poll_parts: tuple[Poll, MultipleChoiceQuestion, list[MultipleChoiceOption]],
) -> None:
    poll, mcq, options = poll_parts
    _blacklist(organization, attendee)
    response = _client(attendee).post(
        f"/api/polls/{poll.id}/vote", data=_vote_payload(mcq, options[0]), content_type="application/json"
    )
    assert response.status_code == 403
    assert not QuestionnaireSubmission.objects.filter(user=attendee, questionnaire=poll.questionnaire).exists()


def test_banned_user_cannot_read_public_poll_detail_or_results(
    organization: Organization,
    revel_user_factory: t.Any,
    poll_parts: tuple[Poll, MultipleChoiceQuestion, list[MultipleChoiceOption]],
) -> None:
    poll, _mcq, _options = poll_parts
    poll.vote_visibility = ResourceVisibility.PUBLIC
    poll.status = Poll.PollStatus.CLOSED
    poll.closed_at = timezone.now()
    poll.save()
    user: RevelUser = revel_user_factory()
    client = _client(user)
    assert client.get(f"/api/polls/{poll.id}/").status_code == 200
    assert client.get(f"/api/polls/{poll.id}/results").status_code == 200
    _ban(organization, user)
    assert client.get(f"/api/polls/{poll.id}/").status_code == 403
    # Results go through the ``for_user`` queryset, which already hides the poll (404).
    assert client.get(f"/api/polls/{poll.id}/results").status_code == 404


def test_blacklisted_user_cannot_read_public_poll_detail(
    organization: Organization,
    revel_user_factory: t.Any,
    poll_parts: tuple[Poll, MultipleChoiceQuestion, list[MultipleChoiceOption]],
) -> None:
    poll, _mcq, _options = poll_parts
    poll.vote_visibility = ResourceVisibility.PUBLIC
    poll.save()
    user: RevelUser = revel_user_factory()
    _blacklist(organization, user)
    assert _client(user).get(f"/api/polls/{poll.id}/").status_code == 403


def test_banned_user_cannot_withdraw_vote(
    organization: Organization,
    attendee: RevelUser,
    poll_parts: tuple[Poll, MultipleChoiceQuestion, list[MultipleChoiceOption]],
) -> None:
    poll, mcq, options = poll_parts
    client = _client(attendee)
    assert (
        client.post(
            f"/api/polls/{poll.id}/vote", data=_vote_payload(mcq, options[0]), content_type="application/json"
        ).status_code
        == 200
    )
    _ban(organization, attendee)
    response = client.delete(f"/api/polls/{poll.id}/vote", content_type="application/json")
    assert response.status_code == 403
    assert QuestionnaireSubmission.objects.filter(user=attendee, questionnaire=poll.questionnaire).exists()


def test_owner_matched_by_blacklist_is_not_excluded(
    organization: Organization,
    poll_parts: tuple[Poll, MultipleChoiceQuestion, list[MultipleChoiceOption]],
) -> None:
    poll, _mcq, _options = poll_parts
    poll.status = Poll.PollStatus.CLOSED
    poll.closed_at = timezone.now()
    poll.save()
    owner = organization.owner
    Blacklist.objects.create(organization=organization, email=owner.email, created_by=owner)
    assert eligibility.is_excluded(owner, poll) is False
    assert _client(owner).get(f"/api/polls/{poll.id}/").status_code == 200
    assert _client(owner).get(f"/api/polls/{poll.id}/results").status_code == 200


def test_can_see_results_refuses_a_banned_user(
    poll_parts: tuple[Poll, MultipleChoiceQuestion, list[MultipleChoiceOption]],
    attendee: RevelUser,
    organization: Organization,
) -> None:
    """The service check refuses a banned user itself, not only the queryset of the results route."""
    poll, _, _ = poll_parts
    poll.status = Poll.PollStatus.CLOSED
    poll.save(update_fields=["status"])
    assert eligibility.can_see_results(attendee, poll) is True

    _ban(organization, attendee)

    assert eligibility.can_see_results(attendee, poll) is False


def test_banned_organization_staff_is_refused_but_platform_staff_is_not(
    poll_parts: tuple[Poll, MultipleChoiceQuestion, list[MultipleChoiceOption]],
    revel_user_factory: t.Any,
    organization: Organization,
) -> None:
    """Organization staff are excluded like everyone else; platform staff are carved out, as in ``for_user``."""
    from events.models import OrganizationStaff

    poll, _, _ = poll_parts
    org_staff: RevelUser = revel_user_factory()
    OrganizationStaff.objects.create(organization=organization, user=org_staff)
    platform_staff: RevelUser = revel_user_factory(is_staff=True)
    for user in (org_staff, platform_staff):
        _blacklist(organization, user)

    assert eligibility.can_see_poll(org_staff, poll) is False
    assert eligibility.can_see_results(org_staff, poll) is False
    assert eligibility.is_excluded(platform_staff, poll) is False
    assert eligibility.can_see_poll(platform_staff, poll) is True
