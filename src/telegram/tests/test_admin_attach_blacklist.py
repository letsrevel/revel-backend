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


_LINKED_ELSEWHERE = "linked to another user"


@pytest.fixture
def other(django_user_model: type[RevelUser]) -> RevelUser:
    return django_user_model.objects.create_user(username="tg_other", email="tg_other@example.com", password="x")


def test_moving_a_row_to_another_account_is_refused(
    admin_client: Client, target: RevelUser, other: RevelUser, entry: Blacklist
) -> None:
    """A move locks the new account and the row in the opposite order to an account deletion (deadlock)."""
    tg = TelegramUser.objects.create(telegram_id=424244, telegram_username="tghandle", user=other)

    response = _post_change(admin_client, tg, user=str(target.pk))

    assert response.status_code == 302
    assert response["Location"] == reverse("admin:telegram_telegramuser_changelist")
    tg.refresh_from_db()
    assert tg.user_id == other.pk
    entry.refresh_from_db()
    assert entry.user_id is None
    assert any(_LINKED_ELSEWHERE in str(m) for m in get_messages(response.wsgi_request))


def test_a_stale_form_cannot_move_a_row_that_was_attached_meanwhile(
    admin_client: Client, tg_row: TelegramUser, target: RevelUser, other: RevelUser, entry: Blacklist
) -> None:
    """The form showed a free row. Another account got it before the POST."""
    TelegramUser.objects.filter(pk=tg_row.pk).update(user=other)

    response = _post_change(admin_client, tg_row, user=str(target.pk))

    assert response.status_code == 302
    tg_row.refresh_from_db()
    assert tg_row.user_id == other.pk
    entry.refresh_from_db()
    assert entry.user_id is None
    assert any(_LINKED_ELSEWHERE in str(m) for m in get_messages(response.wsgi_request))


def test_detaching_saves_and_links_nothing(admin_client: Client, target: RevelUser, entry: Blacklist) -> None:
    tg = TelegramUser.objects.create(telegram_id=424245, telegram_username="tghandle", user=target)

    with patch("events.service.blacklist_service.link_blacklist_entries_by_telegram") as link:
        response = _post_change(admin_client, tg, user="")

    assert response.status_code == 302, response.content[:500]
    tg.refresh_from_db()
    assert tg.user_id is None
    link.assert_not_called()


def test_moving_a_row_without_a_handle_is_refused(admin_client: Client, target: RevelUser, other: RevelUser) -> None:
    """The no-move rule does not depend on the handle: a deletion of the old account collects the row by pk."""
    tg = TelegramUser.objects.create(telegram_id=424246, telegram_username=None, user=other)

    response = _post_change(admin_client, tg, user=str(target.pk))

    assert response.status_code == 302
    tg.refresh_from_db()
    assert tg.user_id == other.pk
    assert any(_LINKED_ELSEWHERE in str(m) for m in get_messages(response.wsgi_request))


def _after_lock(action: t.Callable[[], t.Any]) -> t.Any:
    """Run ``action`` once the account is locked: the admin has loaded the form by then, the row lock is not taken."""
    from events.service.blacklist_service import lock_open_account

    def wrapper(user_id: t.Any) -> bool:
        result = lock_open_account(user_id)
        action()
        return result

    return patch("events.service.blacklist_service.lock_open_account", side_effect=wrapper)


def test_a_handle_only_save_cannot_re_attach_a_row_that_was_detached_meanwhile(
    admin_client: Client, target: RevelUser, entry: Blacklist
) -> None:
    """Another admin detaches the row after this form loaded. The loaded ``user`` must not be written back."""
    tg = TelegramUser.objects.create(telegram_id=424247, telegram_username="oldhandle", user=target)

    with _after_lock(lambda: TelegramUser.objects.filter(pk=tg.pk).update(user=None)):
        response = _post_change(admin_client, tg, telegram_username="tghandle")

    assert response.status_code == 302
    assert response["Location"] == reverse("admin:telegram_telegramuser_changelist")
    tg.refresh_from_db()
    assert tg.user_id is None
    assert tg.telegram_username == "oldhandle"
    entry.refresh_from_db()
    assert entry.user_id is None
    assert any(_LINKED_ELSEWHERE in str(m) for m in get_messages(response.wsgi_request))


def test_a_save_of_a_row_that_was_deleted_meanwhile_says_it_is_gone(
    admin_client: Client, tg_row: TelegramUser, target: RevelUser
) -> None:
    with _after_lock(lambda: TelegramUser.objects.filter(pk=tg_row.pk).delete()):
        response = _post_change(admin_client, tg_row, user=str(target.pk))

    assert response.status_code == 302
    messages_text = [str(m) for m in get_messages(response.wsgi_request)]
    assert any("no longer exists" in m for m in messages_text)
    assert not any(_LINKED_ELSEWHERE in m for m in messages_text)


def test_a_flag_only_save_does_not_write_back_a_user_that_was_detached_meanwhile(
    admin_client: Client, target: RevelUser
) -> None:
    """The row is detached after this POST loaded it. A save that changes only a flag must not write ``user``."""
    from telegram.admin import TelegramUserAdmin

    tg = TelegramUser.objects.create(telegram_id=424248, telegram_username="flaghandle", user=target)
    load = TelegramUserAdmin.get_object

    def load_then_detach(self: TelegramUserAdmin, *args: t.Any, **kwargs: t.Any) -> t.Any:
        obj = load(self, *args, **kwargs)
        TelegramUser.objects.filter(pk=tg.pk).update(user=None)
        return obj

    with patch.object(TelegramUserAdmin, "get_object", load_then_detach):
        response = _post_change(admin_client, tg, was_welcomed="on")

    assert response.status_code == 302, response.content[:500]
    tg.refresh_from_db()
    assert tg.was_welcomed is True
    assert tg.user_id is None


def test_an_add_with_an_account_being_deleted_and_no_handle_is_refused(admin_client: Client, target: RevelUser) -> None:
    """An add that names an account is checked under the account lock, also without a handle."""
    RevelUser.objects.filter(pk=target.pk).update(deletion_requested_at=timezone.now())

    response = admin_client.post(reverse("admin:telegram_telegramuser_add"), {"user": str(target.pk)})

    assert response.status_code == 302
    assert response["Location"] == reverse("admin:telegram_telegramuser_changelist")
    assert not TelegramUser.objects.filter(user=target).exists()
    assert any("being deleted" in str(m) for m in get_messages(response.wsgi_request))
