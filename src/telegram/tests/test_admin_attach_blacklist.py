"""The Telegram admin links blacklist entries under the account lock when it attaches an account and a handle."""

import typing as t
from unittest.mock import patch

import pytest
from django.contrib.messages import get_messages
from django.test.client import Client
from django.urls import reverse
from django.utils import timezone

from accounts.models import RevelUser
from events.models import Blacklist, Organization, OrganizationStaff
from telegram.models import TelegramUser

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def plain_static_storage(settings: t.Any) -> None:
    settings.STORAGES = {
        **settings.STORAGES,
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    }


@pytest.fixture
def admin_client(superuser: RevelUser) -> Client:
    client = Client()
    client.force_login(superuser)
    return client


@pytest.fixture
def org(django_user_model: type[RevelUser]) -> Organization:
    owner = django_user_model.objects.create_user(username="tg_owner", email="tg_owner@example.com", password="x")
    return Organization.objects.create(name="Tg Org", slug="tg-org", owner=owner)


@pytest.fixture
def target(django_user_model: type[RevelUser], org: Organization) -> RevelUser:
    user = django_user_model.objects.create_user(username="tg_target", email="tg_target@example.com", password="x")
    OrganizationStaff.objects.create(organization=org, user=user)
    return user


@pytest.fixture
def entry(org: Organization) -> Blacklist:
    return Blacklist.objects.create(organization=org, telegram_username="TgHandle")


@pytest.fixture
def tg_row() -> TelegramUser:
    return TelegramUser.objects.create(telegram_id=424242, telegram_username="tghandle")


def _post_change(client: Client, tg: TelegramUser, **fields: t.Any) -> t.Any:
    data = {"telegram_username": tg.telegram_username or "", "user": str(tg.user_id or ""), **fields}
    return client.post(reverse("admin:telegram_telegramuser_change", args=[tg.pk]), data)


def test_attaching_an_account_links_the_entries_of_the_handle(
    admin_client: Client, tg_row: TelegramUser, target: RevelUser, entry: Blacklist, org: Organization
) -> None:
    response = _post_change(admin_client, tg_row, user=str(target.pk))

    assert response.status_code == 302, response.content[:500]
    tg_row.refresh_from_db()
    assert tg_row.user_id == target.pk
    entry.refresh_from_db()
    assert entry.user_id == target.pk
    assert not OrganizationStaff.objects.filter(organization=org, user=target).exists()


def test_attaching_an_account_being_deleted_is_refused(
    admin_client: Client, tg_row: TelegramUser, target: RevelUser, entry: Blacklist
) -> None:
    RevelUser.objects.filter(pk=target.pk).update(deletion_requested_at=timezone.now())

    response = _post_change(admin_client, tg_row, user=str(target.pk))

    assert response.status_code == 302
    assert response["Location"] == reverse("admin:telegram_telegramuser_changelist")
    tg_row.refresh_from_db()
    assert tg_row.user_id is None
    entry.refresh_from_db()
    assert entry.user_id is None
    assert any("being deleted" in str(m) for m in get_messages(response.wsgi_request))


def test_a_change_of_another_field_does_not_link(admin_client: Client, target: RevelUser, entry: Blacklist) -> None:
    tg = TelegramUser.objects.create(telegram_id=424243, telegram_username="tghandle", user=target)

    with patch("events.service.blacklist_service.link_blacklist_entries_by_telegram") as link:
        response = _post_change(admin_client, tg, user=str(target.pk), was_welcomed="on")

    assert response.status_code == 302, response.content[:500]
    tg.refresh_from_db()
    assert tg.was_welcomed is True
    link.assert_not_called()
