"""Tests for ``apply_stripe_status`` and the operator events of Stripe status changes (#1681)."""

import threading
import typing as t
from unittest.mock import MagicMock, Mock, patch

import pytest
import stripe
from django.contrib.admin.sites import site
from django.contrib.messages.storage.fallback import FallbackStorage
from django.db import connection

from accounts.admin.user import RevelUserAdmin
from accounts.models import RevelUser
from common.service.stripe_connect_service import apply_stripe_status, sync_account_status
from events.admin.organization import OrganizationAdmin
from events.models import Organization, OrganizationMilestone
from events.service.stripe_webhooks import handle_event
from webhooks import catalog_operator as co
from webhooks.models import OutboundEvent

CONNECTED = co.ORGANIZATION_STRIPE_CONNECTED
DISCONNECTED = co.ORGANIZATION_STRIPE_DISCONNECTED
FETCH = "common.service.stripe_connect_service.get_account_details"


@pytest.fixture(autouse=True)
def fan_out() -> t.Iterator[MagicMock]:
    """Stop the fan-out task from running. The tests read the outbox rows."""
    with patch("webhooks.tasks.fan_out.delay") as m:
        yield m


@pytest.fixture
def stripe_org(organization: Organization) -> Organization:
    """An organization with a Stripe account that is not connected yet."""
    organization.stripe_account_id = "acct_status"
    organization.save(update_fields=["stripe_account_id"])
    return organization


def _apply(org: Organization, connected: bool, ref: str, **kwargs: t.Any) -> None:
    apply_stripe_status(org, charges_enabled=connected, details_submitted=connected, source="verify", ref=ref, **kwargs)


def _status_events() -> t.Any:
    """The Stripe status rows only (``organization.created`` is emitted by the fixture)."""
    return OutboundEvent.objects.filter(type__in=[CONNECTED, DISCONNECTED]).order_by("created_at")


def _types() -> list[str]:
    return list(_status_events().values_list("type", flat=True))


def _request(rf: t.Any, user: RevelUser) -> t.Any:
    request = rf.post("/")
    request.user = user
    request.session = {}
    request._messages = FallbackStorage(request)
    return request


# --- helper -------------------------------------------------------------------------------------------------------


@pytest.mark.django_db
class TestApplyStripeStatus:
    def test_first_connect_emits_with_first_and_records_milestone(self, stripe_org: Organization) -> None:
        _apply(stripe_org, True, "r1")

        event = OutboundEvent.objects.get(type=CONNECTED)
        assert event.payload["first"] is True
        assert OrganizationMilestone.objects.filter(organization=stripe_org).count() == 1
        assert stripe_org.is_stripe_connected, "the caller's instance is updated"

    def test_reconnect_after_disconnect_is_not_first(self, stripe_org: Organization) -> None:
        _apply(stripe_org, True, "r1")
        _apply(stripe_org, False, "r2")
        _apply(stripe_org, True, "r3")

        assert _types() == [CONNECTED, DISCONNECTED, CONNECTED]
        firsts = [e.payload["first"] for e in OutboundEvent.objects.filter(type=CONNECTED).order_by("created_at")]
        assert firsts == [True, False]

    def test_no_transition_emits_nothing(self, stripe_org: Organization) -> None:
        _apply(stripe_org, False, "r0")
        _apply(stripe_org, True, "r1")
        _apply(stripe_org, True, "r2")

        assert _types() == [CONNECTED]

    def test_disconnect_emits_disconnected(self, stripe_org: Organization) -> None:
        _apply(stripe_org, True, "r1")
        _apply(stripe_org, False, "r2")

        assert OutboundEvent.objects.filter(type=DISCONNECTED).count() == 1

    def test_silent_apply_records_and_emits_nothing(self, organization: Organization) -> None:
        _apply(organization, True, "r1", account_id="acct_platform", emit=False)

        organization.refresh_from_db()
        assert organization.is_stripe_connected
        assert not _status_events().exists()
        assert not OrganizationMilestone.objects.exists()

    def test_user_is_a_plain_write(self, user: RevelUser) -> None:
        user.stripe_account_id = "acct_user"
        user.save(update_fields=["stripe_account_id"])

        apply_stripe_status(user, charges_enabled=True, details_submitted=True, source="verify", ref="r")

        user.refresh_from_db()
        assert user.is_stripe_connected
        assert not _status_events().exists()
        assert not OrganizationMilestone.objects.exists()

    def test_account_changed_under_us_skips_the_write(self, stripe_org: Organization) -> None:
        stale = Organization.objects.get(pk=stripe_org.pk)
        Organization.objects.filter(pk=stripe_org.pk).update(stripe_account_id=None)

        _apply(stale, True, "r1")

        stripe_org.refresh_from_db()
        assert not stripe_org.stripe_charges_enabled
        assert not _status_events().exists()
        assert stale.stripe_account_id is None, "the caller's instance shows the cleared account"


@pytest.mark.django_db(transaction=True)
def test_concurrent_connects_emit_exactly_once(stripe_org: Organization) -> None:
    """Two connections apply the same transition at once: the row lock lets only one see it.

    Needs ``transaction=True``: the lock only matters across two real, committed connections.
    """
    barrier = threading.Barrier(2, timeout=10)
    errors: list[BaseException] = []

    def worker(ref: str) -> None:
        try:
            org = Organization.objects.get(pk=stripe_org.pk)
            barrier.wait()
            _apply(org, True, ref)
        except BaseException as exc:  # noqa: BLE001 - surface it in the main thread
            errors.append(exc)
        finally:
            connection.close()

    threads = [threading.Thread(target=worker, args=(f"r{i}",)) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert not errors
    assert OutboundEvent.objects.filter(type=CONNECTED).count() == 1


# --- sync_account_status ------------------------------------------------------------------------------------------


@pytest.mark.django_db
def test_sync_emits_on_transition_and_flags_inaccessible_account(stripe_org: Organization) -> None:
    with patch(FETCH, return_value=Mock(charges_enabled=True, details_submitted=True)):
        sync_account_status(stripe_org)
    assert OutboundEvent.objects.get(type=CONNECTED).payload["source"] == "verify"

    with patch(FETCH, side_effect=stripe.error.PermissionError("nope")):
        assert sync_account_status(stripe_org) is None
    assert OutboundEvent.objects.filter(type=DISCONNECTED).count() == 1


@pytest.mark.django_db
def test_sync_uses_the_helper(stripe_org: Organization) -> None:
    with (
        patch(FETCH, return_value=Mock(charges_enabled=True, details_submitted=False)),
        patch("common.service.stripe_connect_service.apply_stripe_status") as helper,
    ):
        sync_account_status(stripe_org, source="webhook", ref="evt_1")
    helper.assert_called_once_with(
        stripe_org, charges_enabled=True, details_submitted=False, source="webhook", ref="evt_1", emit=True
    )


@pytest.mark.django_db
def test_sync_of_a_platform_bound_organization_is_silent(organization: Organization, settings: t.Any) -> None:
    """The platform account is plumbing: a sync that disconnects it records the change but announces nothing."""
    settings.STRIPE_ACCOUNT = "acct_platform"
    Organization.objects.filter(pk=organization.pk).update(
        stripe_account_id="acct_platform", stripe_charges_enabled=True, stripe_details_submitted=True
    )
    organization.refresh_from_db()

    with patch(FETCH, side_effect=stripe.error.PermissionError("nope")):
        assert sync_account_status(organization) is None

    organization.refresh_from_db()
    assert not organization.stripe_charges_enabled
    assert not _status_events().exists()


@pytest.mark.django_db
def test_sync_returns_none_when_the_account_changed_during_the_fetch(stripe_org: Organization) -> None:
    """The fetched status belongs to the old account: nothing is written and the caller gets None."""

    def clear_then_return(account_id: str) -> Mock:
        Organization.objects.filter(pk=stripe_org.pk).update(stripe_account_id=None)
        return Mock(charges_enabled=True, details_submitted=True)

    with patch(FETCH, side_effect=clear_then_return):
        assert sync_account_status(stripe_org) is None
    assert stripe_org.stripe_account_id is None, "verify returns the current org, not the stale one"

    stripe_org.refresh_from_db()
    assert stripe_org.stripe_account_id is None
    assert not stripe_org.stripe_charges_enabled
    assert not stripe_org.stripe_details_submitted
    assert not _status_events().exists()


# --- webhook ------------------------------------------------------------------------------------------------------


def _account_updated(event_id: str, *, charges: bool) -> stripe.Event:
    return stripe.Event.construct_from(
        {
            "id": event_id,
            "object": "event",
            "type": "account.updated",
            "livemode": False,
            "account": "acct_status",
            "data": {"object": {"id": "acct_status", "charges_enabled": charges, "details_submitted": charges}},
        },
        "sk_test_x",
    )


@pytest.mark.django_db
class TestAccountUpdatedWebhook:
    def test_replay_of_the_same_event_emits_once(self, stripe_org: Organization) -> None:
        event = _account_updated("evt_same", charges=True)
        with patch(FETCH, return_value=Mock(charges_enabled=True, details_submitted=True)):
            handle_event(event)

        # Stripe now reports "disconnected". A replay of the committed event must be a no-op (dedup row),
        # so it neither re-fetches nor applies the new state; only a new event id may do that.
        with patch(FETCH, return_value=Mock(charges_enabled=False, details_submitted=True)) as fetch:
            handle_event(event)

        fetch.assert_not_called()
        stripe_org.refresh_from_db()
        assert stripe_org.is_stripe_connected
        event_row = OutboundEvent.objects.get(type=CONNECTED)
        assert event_row.dedup_key == f"{CONNECTED}:{stripe_org.pk}:evt_same"
        assert _types() == [CONNECTED]

    def test_out_of_order_payloads_do_not_overwrite_stripe_state(self, stripe_org: Organization) -> None:
        # Stripe's current state is "connected"; the later-delivered (older) event carries "not connected".
        with patch(FETCH, return_value=Mock(charges_enabled=True, details_submitted=True)):
            handle_event(_account_updated("evt_new", charges=True))
            handle_event(_account_updated("evt_old", charges=False))

        stripe_org.refresh_from_db()
        assert stripe_org.is_stripe_connected
        assert _types() == [CONNECTED]

    def test_stripe_error_rolls_back_and_propagates(self, stripe_org: Organization) -> None:
        from events.models import StripeWebhookEvent

        with (
            patch(FETCH, side_effect=stripe.error.APIConnectionError("down")),
            pytest.raises(stripe.error.APIConnectionError),
        ):
            handle_event(_account_updated("evt_fail", charges=True))

        assert not StripeWebhookEvent.objects.filter(event_id="evt_fail").exists()
        assert not _status_events().exists()


# --- call sites ---------------------------------------------------------------------------------------------------


@pytest.mark.django_db
class TestAdminSites:
    def test_bind_and_unbind_are_silent(
        self, rf: t.Any, organization: Organization, superuser: RevelUser, settings: t.Any
    ) -> None:
        settings.STRIPE_ACCOUNT = "acct_platform"
        admin = t.cast(OrganizationAdmin, site._registry[Organization])
        qs = Organization.objects.filter(pk=organization.pk)

        admin.bind_platform_stripe_account(_request(rf, superuser), qs)
        admin.unbind_platform_stripe_account(_request(rf, superuser), qs)

        organization.refresh_from_db()
        assert organization.stripe_account_id is None
        assert not _status_events().exists()
        assert not OrganizationMilestone.objects.exists()

    def test_clear_emits_disconnected_only_when_it_was_connected(
        self, rf: t.Any, stripe_org: Organization, superuser: RevelUser
    ) -> None:
        admin = t.cast(OrganizationAdmin, site._registry[Organization])
        qs = Organization.objects.filter(pk=stripe_org.pk)

        admin.clear_stripe_connect_account(_request(rf, superuser), qs)  # not connected: nothing to emit
        assert not _status_events().exists()

        Organization.objects.filter(pk=stripe_org.pk).update(
            stripe_account_id="acct_status", stripe_charges_enabled=True, stripe_details_submitted=True
        )
        admin.clear_stripe_connect_account(_request(rf, superuser), qs)

        stripe_org.refresh_from_db()
        assert stripe_org.stripe_account_id is None
        assert OutboundEvent.objects.get(type=DISCONNECTED).payload["source"] == "admin"

    def test_clear_of_a_platform_bound_organization_is_silent(
        self, rf: t.Any, organization: Organization, superuser: RevelUser, settings: t.Any
    ) -> None:
        settings.STRIPE_ACCOUNT = "acct_platform"
        Organization.objects.filter(pk=organization.pk).update(
            stripe_account_id="acct_platform", stripe_charges_enabled=True, stripe_details_submitted=True
        )
        admin = t.cast(OrganizationAdmin, site._registry[Organization])

        admin.clear_stripe_connect_account(_request(rf, superuser), Organization.objects.filter(pk=organization.pk))

        organization.refresh_from_db()
        assert organization.stripe_account_id is None
        assert not _status_events().exists()

    @pytest.mark.parametrize(
        "action", ["bind_platform_stripe_account", "unbind_platform_stripe_account", "clear_stripe_connect_account"]
    )
    def test_org_admin_actions_use_the_helper(
        self, rf: t.Any, organization: Organization, superuser: RevelUser, settings: t.Any, action: str
    ) -> None:
        settings.STRIPE_ACCOUNT = "acct_platform"
        if action != "bind_platform_stripe_account":
            Organization.objects.filter(pk=organization.pk).update(stripe_account_id="acct_platform")
        admin = t.cast(OrganizationAdmin, site._registry[Organization])

        with patch("events.admin.organization.apply_stripe_status") as helper:
            getattr(admin, action)(_request(rf, superuser), Organization.objects.filter(pk=organization.pk))

        helper.assert_called_once()

    def test_user_admin_clear_uses_the_helper(self, rf: t.Any, superuser: RevelUser) -> None:
        RevelUser.objects.filter(pk=superuser.pk).update(stripe_account_id="acct_u")
        admin = t.cast(RevelUserAdmin, site._registry[RevelUser])

        with patch("accounts.admin.user.apply_stripe_status") as helper:
            admin.clear_stripe_connect_account(_request(rf, superuser), RevelUser.objects.filter(pk=superuser.pk))

        helper.assert_called_once()


@pytest.mark.django_db
def test_webhook_handler_uses_sync(stripe_org: Organization) -> None:
    with patch("events.service.stripe_webhooks.sync_account_status") as sync:
        handle_event(_account_updated("evt_site", charges=True))
    sync.assert_called_once()
    assert sync.call_args.kwargs == {"source": "webhook", "ref": "evt_site"}
