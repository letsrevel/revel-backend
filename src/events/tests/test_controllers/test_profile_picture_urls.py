"""Profile picture URLs in answers that nest a user: each must carry the stored picture."""

import json
import typing as t
from datetime import timedelta

import pytest
from django.conf import settings
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from accounts import schema as account_schema
from accounts.jwt import create_token
from accounts.models import RevelUser
from events.models import Event, Organization, OrganizationMember, OrganizationQuestionnaire
from questionnaires.models import Questionnaire, QuestionnaireSubmission

pytestmark = pytest.mark.django_db

PICTURE_FIELDS = {
    "profile_picture_url": "profile-pictures/u/original.jpg",
    "profile_picture_thumbnail_url": "profile-pictures/u/thumb.jpg",
    "profile_picture_preview_url": "profile-pictures/u/preview.jpg",
}


def _store_picture(user: RevelUser) -> None:
    # A plain update: a save would start the thumbnail task, which needs a real image file.
    RevelUser.objects.filter(pk=user.pk).update(
        profile_picture=PICTURE_FIELDS["profile_picture_url"],
        profile_picture_thumbnail=PICTURE_FIELDS["profile_picture_thumbnail_url"],
        profile_picture_preview=PICTURE_FIELDS["profile_picture_preview_url"],
    )


def _assert_picture(user_data: dict[str, t.Any]) -> None:
    for field, path in PICTURE_FIELDS.items():
        assert user_data[field] is not None, field
        assert path in user_data[field], field


def _assert_no_picture(user_data: dict[str, t.Any]) -> None:
    for field in PICTURE_FIELDS:
        assert user_data[field] is None, field


@pytest.fixture
def member(organization_membership: OrganizationMember) -> OrganizationMember:
    organization_membership.refresh_from_db()
    return organization_membership


def _verify(client: Client, member: OrganizationMember) -> dict[str, t.Any]:
    url = f"/api/organization-admin/{member.organization.slug}/members/verify/{member.qr_payload}"
    response = client.get(url)
    assert response.status_code == 200, response.content
    return t.cast(dict[str, t.Any], response.json()["user"])


def _scan_at_door(client: Client, event: Event, member: OrganizationMember) -> dict[str, t.Any]:
    now = timezone.now()
    event.check_in_starts_at = now - timedelta(hours=1)
    event.check_in_ends_at = now + timedelta(hours=1)
    event.save(update_fields=["check_in_starts_at", "check_in_ends_at"])
    url = reverse("api:check_in_ticket", kwargs={"event_id": event.pk, "code": member.qr_payload})
    response = client.post(url, content_type="application/json")
    assert response.status_code == 200, response.content
    assert response.json()["kind"] == "member"
    return t.cast(dict[str, t.Any], response.json()["member"]["user"])


def test_verify_has_picture(organization_owner_client: Client, member: OrganizationMember) -> None:
    _store_picture(member.user)
    _assert_picture(_verify(organization_owner_client, member))


def test_verify_without_picture(organization_owner_client: Client, member: OrganizationMember) -> None:
    _assert_no_picture(_verify(organization_owner_client, member))


def test_door_scan_has_picture(organization_owner_client: Client, event: Event, member: OrganizationMember) -> None:
    _store_picture(member.user)
    _assert_picture(_scan_at_door(organization_owner_client, event, member))


def test_door_scan_without_picture(organization_owner_client: Client, event: Event, member: OrganizationMember) -> None:
    _assert_no_picture(_scan_at_door(organization_owner_client, event, member))


@pytest.fixture
def submission(organization: Organization, member_user: RevelUser) -> tuple[OrganizationQuestionnaire, str]:
    questionnaire = Questionnaire.objects.create(
        name="Q", evaluation_mode=Questionnaire.QuestionnaireEvaluationMode.MANUAL
    )
    org_questionnaire = OrganizationQuestionnaire.objects.create(organization=organization, questionnaire=questionnaire)
    row = QuestionnaireSubmission.objects.create(
        user=member_user,
        questionnaire=questionnaire,
        status=QuestionnaireSubmission.QuestionnaireSubmissionStatus.READY,
    )
    return org_questionnaire, str(row.id)


@pytest.mark.parametrize("has_picture", [True, False])
def test_submission_list_picture(
    organization_owner_client: Client,
    member_user: RevelUser,
    submission: tuple[OrganizationQuestionnaire, str],
    has_picture: bool,
) -> None:
    if has_picture:
        _store_picture(member_user)
    url = reverse("api:list_submissions", kwargs={"org_questionnaire_id": submission[0].id})
    response = organization_owner_client.get(url)
    assert response.status_code == 200, response.content
    (_assert_picture if has_picture else _assert_no_picture)(response.json()["results"][0]["user"])


@pytest.mark.parametrize("has_picture", [True, False])
def test_submission_detail_picture(
    organization_owner_client: Client,
    member_user: RevelUser,
    submission: tuple[OrganizationQuestionnaire, str],
    has_picture: bool,
) -> None:
    if has_picture:
        _store_picture(member_user)
    url = reverse(
        "api:get_submission_detail",
        kwargs={"org_questionnaire_id": submission[0].id, "submission_id": submission[1]},
    )
    response = organization_owner_client.get(url)
    assert response.status_code == 200, response.content
    (_assert_picture if has_picture else _assert_no_picture)(response.json()["user"])


def _token(payload: account_schema.VerifyEmailJWTPayloadSchema | account_schema.EmailChangeJWTPayloadSchema) -> str:
    return create_token(payload.model_dump(mode="json"), settings.SECRET_KEY, settings.JWT_ALGORITHM)


@pytest.mark.parametrize("has_picture", [True, False])
def test_email_change_confirm_picture(client: Client, member_user: RevelUser, has_picture: bool) -> None:
    if has_picture:
        _store_picture(member_user)
    token = _token(
        account_schema.EmailChangeJWTPayloadSchema(
            user_id=member_user.id,
            email=member_user.email,
            new_email="moved@example.com",
            exp=timezone.now() + settings.VERIFY_TOKEN_LIFETIME,
            iat=timezone.now(),
        )
    )
    response = client.post(
        reverse("api:email-change-confirm"), data=json.dumps({"token": token}), content_type="application/json"
    )
    assert response.status_code == 200, response.content
    (_assert_picture if has_picture else _assert_no_picture)(response.json()["user"])


@pytest.mark.parametrize("has_picture", [True, False])
def test_verify_email_picture(client: Client, member_user: RevelUser, has_picture: bool) -> None:
    RevelUser.objects.filter(pk=member_user.pk).update(email_verified=False)
    if has_picture:
        _store_picture(member_user)
    token = _token(
        account_schema.VerifyEmailJWTPayloadSchema(
            user_id=member_user.id,
            email=member_user.email,
            exp=timezone.now() + settings.VERIFY_TOKEN_LIFETIME,
            iat=timezone.now(),
        )
    )
    response = client.post(
        reverse("api:verify-email"), data=json.dumps({"token": token}), content_type="application/json"
    )
    assert response.status_code == 200, response.content
    (_assert_picture if has_picture else _assert_no_picture)(response.json()["user"])
