"""A user deleted before the locked re-read of its row raises ``Http404``, not ``DoesNotExist`` (#1644).

These two re-reads read ``values()``/``values_list()``, so they turn ``DoesNotExist`` into ``Http404`` by hand.
"""

import typing as t
from unittest.mock import patch

import pytest
from django.conf import settings
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone

from accounts import schema
from accounts.jwt import create_token
from accounts.models import RevelUser
from accounts.service import account as account_service

pytestmark = pytest.mark.django_db


def test_a_guest_deleted_before_its_conversion_raises_http404(guest_user: RevelUser) -> None:
    RevelUser.objects.filter(pk=guest_user.pk).delete()

    with pytest.raises(Http404):
        account_service.convert_guest(guest_user)


def test_a_user_deleted_after_the_email_change_load_raises_http404(user: RevelUser) -> None:
    payload = schema.EmailChangeJWTPayloadSchema(
        user_id=user.id,
        email=user.email,
        new_email="moved@example.com",
        exp=timezone.now() + settings.VERIFY_TOKEN_LIFETIME,
        iat=timezone.now(),
    )
    token = create_token(payload.model_dump(mode="json"), settings.SECRET_KEY, settings.JWT_ALGORITHM)

    def load_then_delete(*args: t.Any, **kwargs: t.Any) -> t.Any:
        loaded = get_object_or_404(*args, **kwargs)
        RevelUser.objects.filter(pk=loaded.pk).delete()  # a delete that commits after the load
        return loaded

    with (
        patch("accounts.service.account.get_object_or_404", side_effect=load_then_delete),
        pytest.raises(Http404),
    ):
        account_service.confirm_email_change(token)
