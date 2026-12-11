"""Controller tests for the membership full-profile requirement (#1853).

Covers ``/apply``, ``/join-eligibility``, ``/subscribe``, the legacy ``/membership-requests``
and the org invitation claim. The service-level cases live in ``test_gates_full_profile.py``.
"""

import typing as t
from decimal import Decimal
from unittest import mock

import pytest
from django.test.client import Client
from django.urls import reverse
from ninja_jwt.tokens import RefreshToken

from accounts.models import RevelUser
from events.models import (
    MembershipSubscription,
    MembershipSubscriptionPlan,
    MembershipTier,
    Organization,
    OrganizationMember,
    OrganizationMembershipRequest,
    OrganizationToken,
)
from notifications.signals import notification_requested

pytestmark = pytest.mark.django_db

ALL_MISSING = ["profile_picture", "pronouns", "name"]


@pytest.fixture
def tier(organization: Organization) -> MembershipTier:
    return MembershipTier.objects.get(organization=organization, name="General membership")


@pytest.fixture(autouse=True)
def full_profile_org(organization: Organization) -> None:
    organization.visibility = Organization.Visibility.PUBLIC
    organization.accept_membership_requests = True
    organization.requires_full_profile = True
    organization.save(update_fields=["visibility", "accept_membership_requests", "requires_full_profile"])


@pytest.fixture
def sent() -> t.Iterator[mock.MagicMock]:
    """Capture every notification the code under test asks for."""
    with mock.patch.object(notification_requested, "send") as send:
        yield send


def _client(user: RevelUser) -> Client:
    return Client(HTTP_AUTHORIZATION=f"Bearer {RefreshToken.for_user(user).access_token}")  # type: ignore[attr-defined]


def _complete_profile(user: RevelUser) -> None:
    RevelUser.objects.filter(pk=user.pk).update(
        profile_picture="profiles/test.jpg", pronouns="they/them", preferred_name="B"
    )
    user.refresh_from_db()


def _assert_complete_profile_body(body: dict[str, t.Any], organization: Organization) -> None:
    assert body["allowed"] is False
    assert body["organization_id"] == str(organization.pk)
    assert body["reason_code"] == "requires_full_profile"
    assert body["next_step"] == "complete_profile"
    assert body["missing_profile_fields"] == ALL_MISSING


def _free_plan(tier: MembershipTier) -> MembershipSubscriptionPlan:
    return MembershipSubscriptionPlan.objects.create(
        tier=tier,
        name="free-plan",
        price=Decimal("0"),
        currency="EUR",
        period_unit="lifetime",
        payment_method="free",
    )


# ---- B: POST /apply ----


def test_apply_with_incomplete_profile_is_400_and_creates_nothing(
    nonmember_user: RevelUser, organization: Organization, tier: MembershipTier, sent: mock.MagicMock
) -> None:
    """The refusal carries the eligibility body. No row is made and staff are not told."""
    url = reverse("api:apply_for_membership", kwargs={"slug": organization.slug})

    response = _client(nonmember_user).post(url, data={"tier_id": str(tier.pk)}, content_type="application/json")

    assert response.status_code == 400, response.content
    _assert_complete_profile_body(response.json(), organization)
    assert not OrganizationMembershipRequest.objects.filter(organization=organization, user=nonmember_user).exists()
    sent.assert_not_called()


def test_apply_with_pending_whitelist_request_and_incomplete_profile_is_400(
    nonmember_user: RevelUser, organization: Organization, tier: MembershipTier, sent: mock.MagicMock
) -> None:
    """A pending whitelist request stops the preview before the profile gate; /apply must still refuse.

    Otherwise the PENDING row it creates is exempt, and a whitelist approval completes the join with an
    incomplete profile.
    """
    from events.models import Blacklist, WhitelistRequest

    WhitelistRequest.objects.create(
        organization=organization, user=nonmember_user, status=WhitelistRequest.Status.PENDING
    )
    url = reverse("api:apply_for_membership", kwargs={"slug": organization.slug})

    with mock.patch(
        "events.service.blacklist_fuzzy.get_fuzzy_blacklist_matches",
        return_value=[(Blacklist(organization=organization, first_name="Jane", last_name="Doe"), 90)],
    ):
        response = _client(nonmember_user).post(url, data={"tier_id": str(tier.id)}, content_type="application/json")

    assert response.status_code == 400, response.content
    _assert_complete_profile_body(response.json(), organization)
    assert not OrganizationMembershipRequest.objects.filter(organization=organization, user=nonmember_user).exists()


def test_apply_works_after_the_profile_is_completed(
    nonmember_user: RevelUser, organization: Organization, tier: MembershipTier
) -> None:
    """The same request succeeds once the profile is complete."""
    url = reverse("api:apply_for_membership", kwargs={"slug": organization.slug})
    client = _client(nonmember_user)
    assert client.post(url, data={"tier_id": str(tier.pk)}, content_type="application/json").status_code == 400

    _complete_profile(nonmember_user)
    response = client.post(url, data={"tier_id": str(tier.pk)}, content_type="application/json")

    assert response.status_code == 201, response.content
    assert OrganizationMembershipRequest.objects.filter(organization=organization, user=nonmember_user).exists()


def test_apply_after_rejection_with_incomplete_profile_is_still_400(
    nonmember_user: RevelUser, organization: Organization, tier: MembershipTier
) -> None:
    """A REJECTED user cannot re-apply around the rule: no new PENDING row appears."""
    OrganizationMembershipRequest.objects.create(
        organization=organization,
        user=nonmember_user,
        tier=tier,
        status=OrganizationMembershipRequest.Status.REJECTED,
    )
    url = reverse("api:apply_for_membership", kwargs={"slug": organization.slug})

    response = _client(nonmember_user).post(url, data={"tier_id": str(tier.pk)}, content_type="application/json")

    assert response.status_code == 400, response.content
    assert response.json()["next_step"] == "complete_profile"
    assert not OrganizationMembershipRequest.objects.filter(
        organization=organization, user=nonmember_user, status=OrganizationMembershipRequest.Status.PENDING
    ).exists()


# ---- C: GET /join-eligibility ----


def test_join_eligibility_reports_complete_profile_verdict(
    nonmember_user: RevelUser, organization: Organization
) -> None:
    """The preview shows the verdict and the missing fields."""
    url = reverse("api:get_join_eligibility", kwargs={"slug": organization.slug})

    response = _client(nonmember_user).get(url)

    assert response.status_code == 200, response.content
    _assert_complete_profile_body(response.json(), organization)


# ---- D: POST /subscribe ----


def test_subscribe_with_incomplete_profile_is_400_and_creates_no_subscription(
    nonmember_user: RevelUser, organization: Organization, tier: MembershipTier
) -> None:
    """A plan subscription is refused with the eligibility body, before any write."""
    plan = _free_plan(tier)
    url = reverse("api:subscribe_to_membership_plan", kwargs={"org_id": organization.id})

    response = _client(nonmember_user).post(url, data={"plan_id": str(plan.id)}, content_type="application/json")

    assert response.status_code == 400, response.content
    body = response.json()
    assert body["reason_code"] == "requires_full_profile"
    assert body["next_step"] == "complete_profile"
    assert body["missing_profile_fields"] == ALL_MISSING
    assert not MembershipSubscription.objects.filter(user=nonmember_user, organization=organization).exists()
    assert not OrganizationMember.objects.filter(user=nonmember_user, organization=organization).exists()


def test_subscribe_free_plan_works_with_complete_profile(
    nonmember_user: RevelUser, organization: Organization, tier: MembershipTier
) -> None:
    """A complete profile is not refused by the rule."""
    _complete_profile(nonmember_user)
    plan = _free_plan(tier)
    url = reverse("api:subscribe_to_membership_plan", kwargs={"org_id": organization.id})

    response = _client(nonmember_user).post(url, data={"plan_id": str(plan.id)}, content_type="application/json")

    assert response.status_code in {200, 201}, response.content
    assert OrganizationMember.objects.filter(
        user=nonmember_user, organization=organization, status=OrganizationMember.MembershipStatus.ACTIVE
    ).exists()


# ---- F: legacy POST /membership-requests ----


def test_legacy_membership_request_with_incomplete_profile_is_400(
    nonmember_user: RevelUser, organization: Organization, sent: mock.MagicMock
) -> None:
    """The legacy endpoint answers 400 with the eligibility body and stores nothing."""
    url = reverse("api:create_membership_request", kwargs={"slug": organization.slug})

    response = _client(nonmember_user).post(url, data={"message": "hi"}, content_type="application/json")

    assert response.status_code == 400, response.content
    _assert_complete_profile_body(response.json(), organization)
    assert not OrganizationMembershipRequest.objects.filter(organization=organization, user=nonmember_user).exists()
    sent.assert_not_called()


def test_legacy_membership_request_with_complete_profile_is_created(
    nonmember_user: RevelUser, organization: Organization
) -> None:
    """A complete profile passes the legacy endpoint."""
    _complete_profile(nonmember_user)
    url = reverse("api:create_membership_request", kwargs={"slug": organization.slug})

    response = _client(nonmember_user).post(url, data={"message": "hi"}, content_type="application/json")

    assert response.status_code == 200, response.content
    assert OrganizationMembershipRequest.objects.filter(organization=organization, user=nonmember_user).exists()


# ---- H: POST /claim-invitation/{token} ----


def test_claim_open_membership_link_with_incomplete_profile_is_400(
    nonmember_user: RevelUser, organization: Organization, organization_token: OrganizationToken
) -> None:
    """The open link answers 400 with the eligibility body. No member is made and the use count stays."""
    url = reverse("api:organization_claim_invitation", kwargs={"token": organization_token.id})

    response = _client(nonmember_user).post(url)

    assert response.status_code == 400, response.content
    assert response.json()["reason_code"] == "requires_full_profile"
    assert response.json()["next_step"] == "complete_profile"
    assert not OrganizationMember.objects.filter(organization=organization, user=nonmember_user).exists()
    organization_token.refresh_from_db()
    assert organization_token.uses == 0
