"""Tests for the operator-scope emitters and the legacy admin-ping tasks that forward to them (#1680)."""

import typing as t
from unittest.mock import MagicMock, patch

import pytest
from django.utils import timezone

from accounts.models import Referral, ReferralApplication, ReferralCode, RevelUser
from accounts.tasks import (
    notify_admin_new_referral_application,
    notify_admin_new_user_joined,
    notify_admin_new_user_joined_discord,
)
from common.models import SiteSettings
from events.models import Organization
from events.tasks import notify_admin_new_organization_discord, notify_admin_new_organization_pushover
from webhooks import catalog
from webhooks import catalog_operator as co
from webhooks.catalog import render
from webhooks.models import Destination, OutboundEvent
from webhooks.service.operator_events import (
    emit_organization_created,
    emit_referral_application_submitted,
    emit_user_joined,
)

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def fan_out() -> t.Iterator[MagicMock]:
    """Stop the fan-out task from running. The tests read the outbox rows."""
    with patch("webhooks.tasks.fan_out.delay") as m:
        yield m


def _only(type_: str) -> OutboundEvent:
    return OutboundEvent.objects.get(type=type_)


def _dest(provider: str, *, include_pii: bool = True) -> Destination:
    return Destination(
        scope=Destination.Scope.OPERATOR, provider=provider, name="d", event_types=[], include_pii=include_pii
    )


def _referred_user(user: RevelUser, referrer_email: str = "r@b.c") -> RevelUser:
    referrer = RevelUser.objects.create_user(username=referrer_email, email=referrer_email, password="x")
    Referral.objects.create(
        referral_code=ReferralCode.objects.create(user=referrer, code="REF12345"), referred_user=user
    )
    return user


# --- emitters --------------------------------------------------------------------------------------------------


def test_registered_user(user: RevelUser) -> None:
    emit_user_joined(user)
    event = _only(co.USER_REGISTERED)
    assert event.organization_id is None
    assert event.dedup_key == f"user.registered:{user.id}"
    assert event.payload == {
        "user_id": str(user.id),
        "email": user.email,
        "referrer_id": None,
        "referrer_email": None,
        "converted": False,
        "registered_user_count": RevelUser.objects.filter(guest=False).count(),
    }


def test_guest_user(revel_user_factory: t.Any) -> None:
    guest = revel_user_factory(guest=True)
    emit_user_joined(guest)
    event = _only(co.USER_GUEST_CREATED)
    assert event.dedup_key == f"user.guest_created:{guest.id}"
    assert event.payload == {
        "user_id": str(guest.id),
        "email": guest.email,
        "referrer_id": None,
        "referrer_email": None,
        "registered_user_count": RevelUser.objects.filter(guest=False).count(),
    }
    assert not OutboundEvent.objects.filter(type=co.USER_REGISTERED).exists()


def test_converted_guest_keeps_both_events(revel_user_factory: t.Any) -> None:
    guest = revel_user_factory(guest=True)
    emit_user_joined(guest)
    guest.guest = False
    guest.save()
    emit_user_joined(guest, converted=True)
    assert _only(co.USER_GUEST_CREATED).dedup_key == f"user.guest_created:{guest.id}"
    registered = _only(co.USER_REGISTERED)
    assert registered.dedup_key == f"user.registered:{guest.id}"
    assert registered.payload["converted"] is True


def test_referrer_email_in_payload(user: RevelUser) -> None:
    _referred_user(user)
    referrer = RevelUser.objects.get(email="r@b.c")
    emit_user_joined(user)
    payload = _only(co.USER_REGISTERED).payload
    assert payload["referrer_email"] == "r@b.c"
    assert payload["referrer_id"] == str(referrer.id)


def test_guest_ping_names_the_referrer(revel_user_factory: t.Any) -> None:
    """The guest Pushover ping keeps the "Referred by" line of the legacy task."""
    guest = _referred_user(revel_user_factory(guest=True))
    emit_user_joined(guest)
    event = _only(co.USER_GUEST_CREATED)
    assert event.payload["referrer_email"] == "r@b.c"
    item = render(event, _dest(Destination.Provider.PUSHOVER))
    assert "Referred by: r@b.c" in item.description


def test_legacy_forwarding_tasks_store_no_result() -> None:
    """``CELERY_RESULT_EXTENDED`` would store the task args (emails, recap text) with a result."""
    from events.tasks import admin_recap

    tasks: list[t.Any] = [
        notify_admin_new_user_joined,
        notify_admin_new_user_joined_discord,
        notify_admin_new_referral_application,
        notify_admin_new_organization_pushover,
        notify_admin_new_organization_discord,
        admin_recap.send_admin_recap_pushover,
        admin_recap.send_admin_recap_discord,
        admin_recap.send_daily_admin_recap,
    ]
    assert all(task.ignore_result for task in tasks)


def test_second_emit_is_a_no_op(user: RevelUser, organization: Organization, fan_out: MagicMock) -> None:
    app = ReferralApplication.objects.create(email="x@example.com", code="CODE", note="n")
    emit_user_joined(user)
    emit_organization_created(organization)
    emit_referral_application_submitted(app)
    count = OutboundEvent.objects.count()
    emit_user_joined(user)
    emit_organization_created(organization)
    emit_referral_application_submitted(app)
    assert OutboundEvent.objects.count() == count


def test_organization_created(organization: Organization) -> None:
    emit_organization_created(organization)
    event = _only(co.ORGANIZATION_CREATED)
    assert event.dedup_key == f"organization.created:{organization.id}"
    assert event.payload == {
        "organization_id": str(organization.id),
        "name": organization.name,
        "owner_id": str(organization.owner_id),
        "owner_email": organization.owner.email,
        "organization_count": Organization.objects.count(),
    }


def test_referral_application_note_is_capped() -> None:
    app = ReferralApplication.objects.create(email="x@example.com", code="CODE", note="n" * 900)
    emit_referral_application_submitted(app)
    event = _only(co.REFERRAL_APPLICATION_SUBMITTED)
    assert event.dedup_key == f"referral.application_submitted:{app.id}"
    assert event.payload == {
        "application_id": str(app.id),
        "email": "x@example.com",
        "code": "CODE",
        "note": "n" * co.REFERRAL_NOTE_LIMIT,
    }


# --- signals and the service -----------------------------------------------------------------------------------


@pytest.fixture
def flags_off() -> None:
    site = SiteSettings.get_solo()
    site.notify_user_joined = site.notify_guest_user_joined = site.notify_organization_created = False
    site.save()


def test_signal_emits_with_flags_off(
    flags_off: None, revel_user_factory: t.Any, django_capture_on_commit_callbacks: t.Any
) -> None:
    with django_capture_on_commit_callbacks(execute=True):
        user = revel_user_factory()
        guest = revel_user_factory(guest=True)
    assert _only(co.USER_REGISTERED).payload["user_id"] == str(user.id)
    assert _only(co.USER_GUEST_CREATED).payload["user_id"] == str(guest.id)


def test_signal_sees_referral_created_after_the_user(
    django_capture_on_commit_callbacks: t.Any, revel_user_factory: t.Any
) -> None:
    referrer = revel_user_factory(email="r@b.c")
    code = ReferralCode.objects.create(user=referrer, code="REF12345")
    with django_capture_on_commit_callbacks(execute=True):
        user = revel_user_factory()
        Referral.objects.create(referral_code=code, referred_user=user)
    assert OutboundEvent.objects.get(dedup_key=f"user.registered:{user.id}").payload["referrer_email"] == "r@b.c"


def test_guest_conversion_signal_emits_with_flags_off(
    flags_off: None, revel_user_factory: t.Any, django_capture_on_commit_callbacks: t.Any
) -> None:
    from accounts.dispatch import guest_converted

    guest = revel_user_factory(guest=True)
    guest.guest = False
    guest.save()
    with django_capture_on_commit_callbacks(execute=True):
        guest_converted.send(sender=RevelUser, user=guest)
    assert _only(co.USER_REGISTERED).payload["converted"] is True


def test_organization_signal_emits_with_flag_off(flags_off: None, user: RevelUser) -> None:
    org = Organization.objects.create(name="Acme", slug="acme", owner=user)
    assert _only(co.ORGANIZATION_CREATED).payload["organization_id"] == str(org.id)


def test_submit_application_emits_in_the_transaction() -> None:
    from accounts.service import referral_application_service as svc

    site = SiteSettings.get_solo()
    site.referral_applications_enabled = True
    site.save()
    with patch("accounts.tasks.send_account_email.delay"):
        app = svc.submit_application(email="x@example.com", code="mycode", note="hello")
    assert app is not None
    assert _only(co.REFERRAL_APPLICATION_SUBMITTED).payload["application_id"] == str(app.id)


# --- legacy tasks ----------------------------------------------------------------------------------------------


def test_user_task_forwards(user: RevelUser) -> None:
    result = notify_admin_new_user_joined(user_id=str(user.id), user_email=user.email, is_guest=False, converted=True)
    assert result == {"status": "forwarded"}
    assert _only(co.USER_REGISTERED).payload["converted"] is True


def test_queued_guest_and_conversion_messages_each_emit(revel_user_factory: t.Any) -> None:
    """The guest flag is already False when both queued messages run; the captured flag still wins."""
    user = revel_user_factory(guest=False)
    assert notify_admin_new_user_joined(user_id=str(user.id), is_guest=True) == {"status": "forwarded"}
    assert notify_admin_new_user_joined(user_id=str(user.id), is_guest=False, converted=True) == {"status": "forwarded"}
    assert _only(co.USER_GUEST_CREATED).dedup_key == f"user.guest_created:{user.id}"
    assert _only(co.USER_REGISTERED).payload["converted"] is True


def test_user_task_missing_user() -> None:
    result = notify_admin_new_user_joined(
        user_id="00000000-0000-0000-0000-000000000000", user_email="a@b.c", is_guest=False
    )
    assert result == {"status": "skipped", "reason": "user_missing"}
    assert not OutboundEvent.objects.exists()


def test_user_discord_task_is_a_no_op() -> None:
    assert notify_admin_new_user_joined_discord(is_guest=False) == {
        "status": "skipped",
        "reason": "moved_to_webhooks",
    }
    assert not OutboundEvent.objects.exists()


def test_referral_task_forwards_and_skips_missing() -> None:
    app = ReferralApplication.objects.create(email="x@example.com", code="CODE", note="n")
    assert notify_admin_new_referral_application(application_id=str(app.id)) == {"status": "forwarded"}
    assert _only(co.REFERRAL_APPLICATION_SUBMITTED).payload["application_id"] == str(app.id)
    result = notify_admin_new_referral_application(application_id="00000000-0000-0000-0000-000000000000")
    assert result["status"] == "skipped"


def test_organization_tasks(organization: Organization) -> None:
    OutboundEvent.objects.all().delete()  # the organization fixture already emitted
    assert notify_admin_new_organization_discord(organization_id=str(organization.id))["status"] == "skipped"
    assert not OutboundEvent.objects.exists()
    assert notify_admin_new_organization_pushover(organization_id=str(organization.id)) == {"status": "forwarded"}
    assert _only(co.ORGANIZATION_CREATED).payload["organization_id"] == str(organization.id)
    missing = notify_admin_new_organization_pushover(organization_id="00000000-0000-0000-0000-000000000000")
    assert missing["status"] == "skipped"


# --- rendering: the wording of the old pings -------------------------------------------------------------------


def _render(provider: str, include_pii: bool = True) -> t.Callable[[OutboundEvent], tuple[str, str]]:
    dest = _dest(provider, include_pii=include_pii)

    def go(event: OutboundEvent) -> tuple[str, str]:
        item = render(event, dest)
        return item.title, item.description

    return go


def _event(type_: str, payload: dict[str, t.Any]) -> OutboundEvent:
    return OutboundEvent(type=type_, payload=payload, dedup_key="k", created_at=timezone.now())


USER_PAYLOAD = {
    "user_id": "u",
    "email": "a@b.c",
    "referrer_email": "r@b.c",
    "converted": False,
    "registered_user_count": 3,
}
PUSHOVER = Destination.Provider.PUSHOVER
DISCORD = Destination.Provider.DISCORD


def test_render_pushover_user() -> None:
    assert _render(PUSHOVER)(_event(co.USER_REGISTERED, USER_PAYLOAD)) == (
        "New User",
        "New user joined: a@b.c\nReferred by: r@b.c\nWe now have 3 users!",
    )


def test_render_pushover_user_without_pii() -> None:
    title, message = _render(PUSHOVER, include_pii=False)(_event(co.USER_REGISTERED, USER_PAYLOAD))
    assert title == "New User"
    assert "@" not in message
    assert "We now have 3 users!" in message


def test_render_pushover_guest() -> None:
    payload = {"user_id": "u", "email": "g@b.c", "registered_user_count": 5}
    assert _render(PUSHOVER)(_event(co.USER_GUEST_CREATED, payload)) == (
        "New Guest User",
        "New guest user joined: g@b.c\nWe now have 5 users!",
    )


def test_render_pushover_organization() -> None:
    payload = {"organization_id": "o", "name": "Acme", "owner_email": "o@b.c", "organization_count": 4}
    assert _render(PUSHOVER)(_event(co.ORGANIZATION_CREATED, payload)) == (
        "New Organization",
        "New organization: Acme\nOwner: o@b.c\nWe now have 4 organizations!",
    )


def test_render_pushover_referral() -> None:
    payload = {"application_id": "a", "email": "x@b.c", "code": "CODE", "note": "note"}
    assert _render(PUSHOVER)(_event(co.REFERRAL_APPLICATION_SUBMITTED, payload)) == (
        "New referral application",
        "x@b.c wants code 'CODE'\n\nnote",
    )


def test_render_discord_user_never_shows_an_email() -> None:
    item = render(_event(co.USER_REGISTERED, USER_PAYLOAD), _dest(DISCORD))
    assert item.description == "🎉 A new user joined! We now have 3 users."
    assert "@" not in repr(item)


def test_render_discord_organization() -> None:
    payload = {"organization_id": "o", "name": "Acme", "owner_email": "o@b.c", "organization_count": 4}
    assert _render(DISCORD)(_event(co.ORGANIZATION_CREATED, payload))[1] == (
        "🏛️ New organization created: **Acme** (owner: o@b.c). We now have 4 organizations."
    )


def test_every_operator_spec_has_a_renderer_for_each_provider() -> None:
    """A missing renderer falls back to the raw-data default renderer, which can show emails."""
    specs = [s for s in catalog.CATALOG.values() if Destination.Scope.OPERATOR in s.scopes and s.type != "webhook.test"]
    assert specs
    for spec in specs:
        missing = {p.value for p in Destination.Provider} - {str(k) for k in spec.renderers}
        assert not missing, f"{spec.type} has no renderer for {missing}"


def test_render_slack_user_never_shows_an_email() -> None:
    item = render(_event(co.USER_REGISTERED, USER_PAYLOAD), _dest(Destination.Provider.SLACK))
    assert item.description == "🎉 A new user joined! We now have 3 users."
    assert "@" not in repr(item)
