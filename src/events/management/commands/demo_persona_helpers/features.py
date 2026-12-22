# src/events/management/commands/demo_persona_helpers/features.py
# ruff: noqa: E501
"""Helpers for the features that several demo personas show: memberships, polls, announcements, join requests."""

import datetime as dt
import typing as t
from decimal import Decimal

from django.utils import timezone

from accounts.models import RevelUser
from events import models as events_models
from events.schema import AnnouncementCreateSchema
from events.service import announcement_service, organization_service
from events.suppression import suppress_outbound_events
from polls.models import Poll
from polls.schema import McAnswerInput, PollCreateSchema, PollVoteSchema
from polls.service import poll_service
from questionnaires.models import Questionnaire
from questionnaires.schema import MultipleChoiceOptionCreateSchema, MultipleChoiceQuestionCreateSchema

from ..demo_video_helpers.base import DEFAULT_MEMBERSHIP_TIER_NAME, upsert_membership
from .base import seed_tier

#: Deliberately fake: the ``00`` check digits make this IBAN invalid.
MEMBERSHIP_PAYMENT_INSTRUCTIONS = "Please pay your yearly fee by bank transfer to **AT00 0000 0000 0000 0000** (demo account, not real) and use your name as the reference."


def membership_tiers(
    organization: events_models.Organization, *tiers: tuple[str, str]
) -> list[events_models.MembershipTier]:
    """Replace the unused default membership tier with ``(name, description)`` tiers."""
    organization.tiers.filter(name=DEFAULT_MEMBERSHIP_TIER_NAME).delete()
    return [
        events_models.MembershipTier.objects.create(
            organization=organization, name=name, description=description, display_order=order
        )
        for order, (name, description) in enumerate(tiers)
    ]


def annual_members(tier: events_models.MembershipTier, price: str, users: t.Sequence[RevelUser]) -> None:
    """An OFFLINE yearly plan on ``tier``, with a paid, ACTIVE subscription for each user.

    Writes rows directly: the subscription services send mandatory payment emails.
    """
    plan = events_models.MembershipSubscriptionPlan.objects.create(
        tier=tier,
        name="Annual",
        price=Decimal(price),
        currency="EUR",
        period_unit=events_models.MembershipSubscriptionPlan.PeriodUnit.YEAR,
        payment_method=events_models.MembershipSubscriptionPlan.PaymentMethod.OFFLINE,
        payment_instructions=MEMBERSHIP_PAYMENT_INSTRUCTIONS,
    )
    organization = tier.organization
    for index, user in enumerate(users):
        upsert_membership(organization, user, tier)
        start = timezone.now() - dt.timedelta(days=30 + 17 * index)
        end = start + dt.timedelta(days=365)
        subscription = events_models.MembershipSubscription.objects.create(
            user=user,
            plan=plan,
            organization=organization,
            status=events_models.MembershipSubscription.SubscriptionStatus.ACTIVE,
            current_period_start=start,
            current_period_end=end,
        )
        events_models.MembershipPayment.objects.create(
            subscription=subscription,
            amount=plan.price,
            currency=plan.currency,
            status=events_models.MembershipPayment.PaymentStatus.SUCCEEDED,
            period_start=start,
            period_end=end,
            occurred_at=start,
            recorded_by=organization.owner,
        )


def member_tier(
    event: events_models.Event,
    name: str,
    price: str,
    membership_tiers: t.Sequence[events_models.MembershipTier],
    **extra: t.Any,
) -> events_models.TicketTier:
    """A ticket tier that only members of ``membership_tiers`` can buy."""
    tier = seed_tier(event, name, price, purchasable_by=events_models.TicketTier.PurchasableBy.MEMBERS, **extra)
    tier.restricted_to_membership_tiers.set(membership_tiers)
    return tier


def open_poll(
    organization: events_models.Organization,
    *,
    name: str,
    description: str,
    question: str,
    options: t.Sequence[str],
    votes: t.Sequence[tuple[RevelUser, int]],
    visibility: events_models.ResourceVisibility,
    closes_at: dt.datetime,
) -> Poll:
    """An open single-choice poll with ``votes`` as ``(user, option index)``. ``visibility`` covers votes and results."""
    poll = poll_service.create_poll(
        organization,
        PollCreateSchema(
            name=name,
            description=description,
            status=Questionnaire.QuestionnaireStatus.PUBLISHED,
            multiplechoicequestion_questions=[
                MultipleChoiceQuestionCreateSchema(
                    question=question,
                    is_mandatory=True,
                    shuffle_options=False,
                    options=[
                        MultipleChoiceOptionCreateSchema(option=option, order=order)
                        for order, option in enumerate(options, 1)
                    ],
                )
            ],
            vote_visibility=visibility,
            result_visibility=visibility,
            result_timing=Poll.PollResultTiming.AFTER_VOTE,
            allow_vote_changes=True,
            closes_at=closes_at,
        ),
    )
    poll = poll_service.open_poll(poll)
    mc_question = poll.questionnaire.multiplechoicequestion_questions.get()
    option_ids = [option.id for option in mc_question.options.order_by("order")]
    for user, index in votes:
        answer = McAnswerInput(question_id=mc_question.id, option_ids=[option_ids[index]])
        poll_service.vote(user=user, poll_id=poll.id, payload=PollVoteSchema(mc_answers=[answer]))
    return poll


def announce(organization: events_models.Organization, *, title: str, body: str) -> events_models.Announcement:
    """Send an announcement from the owner to all members."""
    announcement = announcement_service.create_announcement(
        organization,
        organization.owner,
        AnnouncementCreateSchema(title=title, body=body, target_all_members=True),
    )
    announcement_service.send_announcement(announcement)
    announcement.refresh_from_db()
    return announcement


def request_membership(organization: events_models.Organization, requests: t.Sequence[tuple[RevelUser, str]]) -> None:
    """One pending membership request for each ``(user, message)``."""
    with suppress_outbound_events():
        for user, message in requests:
            organization_service.create_membership_request(organization, user, message)
