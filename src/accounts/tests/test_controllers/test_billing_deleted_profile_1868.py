"""A billing profile deleted during a request answers 404, not 500 (#1868).

Each test deletes the row after the request loaded it. That is what a ``DELETE /me/billing`` that commits at that
moment does.
"""

import typing as t
from unittest.mock import patch

import pytest
from django.db import DatabaseError
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.test.client import Client
from django.urls import reverse

from accounts.models import RevelUser, UserBillingProfile
from common.service import vies_service
from common.service.vies_service import VIESValidationResult
from events.models import Organization, OrganizationQuestionnaire
from questionnaires.models import Questionnaire

pytestmark = pytest.mark.django_db

_VALIDATE = "common.service.vies_service.validate_vat_id"


@pytest.fixture
def profile(user: RevelUser) -> UserBillingProfile:
    return UserBillingProfile.objects.create(user=user, billing_name="Test User", vat_country_code="IT")


def _vies(valid: bool) -> VIESValidationResult:
    return VIESValidationResult(valid=valid, name="Test", address="Road 1", request_identifier="r")


@pytest.mark.parametrize(
    ("method", "url_name", "body"),
    [
        ("put", "update_billing_profile", {"billing_name": "New"}),
        ("put", "set_billing_vat_id", {"vat_id": "IT12345678901"}),
        ("delete", "delete_billing_vat_id", None),
    ],
)
def test_a_profile_deleted_after_the_load_answers_404(
    auth_client: Client, profile: UserBillingProfile, method: str, url_name: str, body: dict[str, str] | None
) -> None:
    def load_then_delete(*args: t.Any, **kwargs: t.Any) -> t.Any:
        loaded = get_object_or_404(*args, **kwargs)
        UserBillingProfile.objects.filter(pk=loaded.pk).delete()
        return loaded

    with (
        patch("accounts.controllers.billing.get_object_or_404", side_effect=load_then_delete),
        patch(_VALIDATE, return_value=_vies(True)),
    ):
        response = getattr(auth_client, method)(reverse(f"api:{url_name}"), data=body, content_type="application/json")

    assert response.status_code == 404, response.content
    assert not UserBillingProfile.objects.filter(pk=profile.pk).exists()


@pytest.mark.parametrize("valid", [True, False])
def test_a_profile_deleted_during_the_vies_call_raises_http404(profile: UserBillingProfile, valid: bool) -> None:
    def delete_then_answer(*args: t.Any, **kwargs: t.Any) -> VIESValidationResult:
        UserBillingProfile.objects.filter(pk=profile.pk).delete()
        return _vies(valid)

    with patch(_VALIDATE, side_effect=delete_then_answer), pytest.raises(Http404):
        vies_service.set_vat_id(profile, "IT12345678901", entity_id="x", entity_type="user")


def test_a_database_error_on_a_row_that_exists_passes_through(profile: UserBillingProfile) -> None:
    with (
        patch.object(UserBillingProfile, "save", side_effect=DatabaseError("other failure")),
        pytest.raises(DatabaseError, match="other failure"),
    ):
        vies_service.clear_vat_fields(profile)


def test_a_deleted_questionnaire_of_an_organization_that_exists_is_not_a_404(user: RevelUser) -> None:
    """``Organization.clean`` reads the linked questionnaire. That row is missing here, not the organization."""
    organization = Organization.objects.create(name="Org 1868", slug="org-1868", owner=user)
    link = OrganizationQuestionnaire.objects.create(
        organization=organization,
        questionnaire=Questionnaire.objects.create(name="Membership 1868"),
        questionnaire_type=OrganizationQuestionnaire.QuestionnaireType.MEMBERSHIP,
    )
    Organization.objects.filter(pk=organization.pk).update(default_membership_questionnaire=link)
    loaded = Organization.objects.get(pk=organization.pk)
    link.delete()

    with pytest.raises(OrganizationQuestionnaire.DoesNotExist):
        vies_service.update_billing_info(loaded, {"billing_name": "New"})
