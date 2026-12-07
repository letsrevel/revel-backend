"""The owner review marker (#1747): an ownership transfer holds a destination for the new owner.

The marker is separate from ``disabled_reason``, so an admin lock, a gone or a failing reason survives a transfer,
and lifting an admin lock never enables a destination the new owner has not reviewed.
"""

import importlib
import typing as t
from unittest.mock import MagicMock, patch

import pytest
from django.apps import apps
from django.contrib import admin
from django.db import connection, transaction
from django.test import RequestFactory
from django.test.client import Client
from django.test.utils import CaptureQueriesContext

from accounts.models import RevelUser
from common.tests.test_not_impersonated import impersonated_client
from events.models import Organization
from notifications.enums import NotificationType
from webhooks.admin import DestinationAdmin
from webhooks.exceptions import OwnerReviewRequiredError
from webhooks.models import Delivery, Destination
from webhooks.owner_review import under_owner_review
from webhooks.schema import DestinationSchema, DestinationUpdateSchema
from webhooks.service import destinations as destination_service
from webhooks.service import org_destinations
from webhooks.service.destinations import AdminEnableResult
from webhooks.tests.helpers import make_delivery, make_destination
from webhooks.tests.test_admin import NO_MANIFEST_STORAGE, _post

pytestmark = pytest.mark.django_db

TRANSFER = destination_service.DISABLED_BY_OWNERSHIP_TRANSFER
ADMIN = destination_service.DISABLED_BY_ADMIN
CaptureOnCommit = t.Callable[..., t.Any]


@pytest.fixture
def notify() -> t.Iterator[MagicMock]:
    with patch("notifications.service.notification_helpers.notify_org_staff") as mock:
        yield mock


def _org_dest(organization: Organization, **kwargs: t.Any) -> Destination:
    return make_destination(Destination.Scope.ORGANIZATION, organization, event_types=["ticket.sold"], **kwargs)


def _reload(dest: Destination) -> Destination:
    return Destination.objects.get(pk=dest.pk)


def _reason_codes(notify: MagicMock) -> list[str]:
    return [call.kwargs["context"]["reason_code"] for call in notify.call_args_list]


def _admin_locked_then_transferred(
    organization: Organization, capture: CaptureOnCommit, notify: MagicMock
) -> Destination:
    """An admin-locked destination goes through an ownership transfer. The notifier mock is reset afterwards."""
    dest = _org_dest(organization)
    destination_service.disable_by_admin(dest)
    with capture(execute=True):
        org_destinations.disable_for_ownership_transfer(organization)
    notify.reset_mock()
    return _reload(dest)


# --- transfer: marker on every row, reasons kept -------------------------------------------------------------


@pytest.mark.parametrize("reason", ["gone: HTTP 404", "failing: 10 failures", ADMIN, "disabled by the organization"])
def test_transfer_keeps_the_earlier_reason_and_sets_the_marker(organization: Organization, reason: str) -> None:
    dest = _org_dest(organization, enabled=False, disabled_reason=reason)

    assert org_destinations.disable_for_ownership_transfer(organization) == 0

    dest = _reload(dest)
    assert dest.disabled_reason == reason
    assert dest.owner_review_required is True
    assert dest.enabled is False


def test_transfer_of_an_enabled_destination_sets_reason_and_marker(organization: Organization) -> None:
    dest = _org_dest(organization)

    assert org_destinations.disable_for_ownership_transfer(organization) == 1

    dest = _reload(dest)
    assert (dest.enabled, dest.disabled_reason, dest.owner_review_required) == (False, TRANSFER, True)


def test_staff_cannot_enable_a_transferred_gone_destination_but_the_owner_can(organization: Organization) -> None:
    """Without the marker the reason says "gone", so a previous owner who stayed staff could enable it."""
    dest = _org_dest(organization, enabled=False, disabled_reason="gone: HTTP 404")
    org_destinations.disable_for_ownership_transfer(organization)
    staff = RevelUser.objects.create_user(username="staff", email="staff@example.com", password="x")

    with pytest.raises(OwnerReviewRequiredError):
        org_destinations.enable_destination(_reload(dest), staff)
    assert _reload(dest).enabled is False

    org_destinations.enable_destination(_reload(dest), organization.owner)

    dest = _reload(dest)
    assert (dest.enabled, dest.disabled_reason, dest.owner_review_required) == (True, "", False)


def test_test_send_of_a_marked_destination_is_for_the_owner_only(organization: Organization) -> None:
    dest = _org_dest(organization, enabled=False, disabled_reason="gone: HTTP 404")
    org_destinations.disable_for_ownership_transfer(organization)

    with pytest.raises(OwnerReviewRequiredError), patch("webhooks.service.org_destinations.send_test") as send:
        org_destinations.test_destination(dest, None)
    send.assert_not_called()


def test_org_disable_keeps_the_reason_of_a_marked_destination(organization: Organization) -> None:
    dest = _org_dest(organization, enabled=False, disabled_reason="gone: HTTP 404")
    org_destinations.disable_for_ownership_transfer(organization)

    org_destinations.disable_destination(_reload(dest))

    assert _reload(dest).disabled_reason == "gone: HTTP 404"


# --- admin lock lifted after a transfer ----------------------------------------------------------------------


def test_lifting_an_admin_lock_after_a_transfer_goes_to_owner_review(
    organization: Organization, notify: MagicMock, django_capture_on_commit_callbacks: CaptureOnCommit
) -> None:
    dest = _admin_locked_then_transferred(organization, django_capture_on_commit_callbacks, notify)
    assert dest.disabled_reason == ADMIN

    with django_capture_on_commit_callbacks(execute=True):
        result = destination_service.enable_by_admin(dest)

    assert result is AdminEnableResult.OWNER_REVIEW
    dest = _reload(dest)
    assert (dest.enabled, dest.disabled_reason, dest.owner_review_required) == (False, TRANSFER, True)
    assert _reason_codes(notify) == ["ownership_transfer"]
    assert notify.call_args.kwargs["notification_type"] == NotificationType.WEBHOOK_DESTINATION_DISABLED
    assert notify.call_args.kwargs["recipients"] == [organization.owner]
    # A second lift finds the reason already moved to the review: nothing changes, no second notice.
    with django_capture_on_commit_callbacks(execute=True):
        assert destination_service.enable_by_admin(dest) is AdminEnableResult.UNCHANGED
    assert notify.call_count == 1


def test_admin_bulk_action_sends_a_lifted_lock_to_owner_review(
    organization: Organization,
    superuser: RevelUser,
    notify: MagicMock,
    django_capture_on_commit_callbacks: CaptureOnCommit,
) -> None:
    dest = _admin_locked_then_transferred(organization, django_capture_on_commit_callbacks, notify)
    operator = make_destination(enabled=False)
    model_admin = DestinationAdmin(Destination, admin.site)
    request = RequestFactory().post("/")
    request.user = superuser
    messages: list[str] = []

    with (
        patch.object(model_admin, "message_user", side_effect=lambda _r, msg, *_a: messages.append(str(msg))),
        django_capture_on_commit_callbacks(execute=True),
    ):
        model_admin.enable_destinations(request, Destination.objects.filter(pk__in=[dest.pk, operator.pk]))

    assert (_reload(dest).enabled, _reload(dest).disabled_reason) == (False, TRANSFER)
    assert _reload(operator).enabled is True
    assert messages == ["1 destinations enabled.", "1 destinations are waiting for the owner's review."]
    assert _reason_codes(notify) == ["ownership_transfer"]


def test_admin_bulk_enable_leaves_a_destination_under_review(
    organization: Organization,
    superuser: RevelUser,
    notify: MagicMock,
    django_capture_on_commit_callbacks: CaptureOnCommit,
) -> None:
    dest = _org_dest(organization)
    org_destinations.disable_for_ownership_transfer(organization)
    model_admin = DestinationAdmin(Destination, admin.site)
    request = RequestFactory().post("/")
    request.user = superuser
    messages: list[str] = []

    with (
        patch.object(model_admin, "message_user", side_effect=lambda _r, msg, *_a: messages.append(str(msg))),
        django_capture_on_commit_callbacks(execute=True),
    ):
        model_admin.enable_destinations(request, Destination.objects.filter(pk=dest.pk))

    dest = _reload(dest)
    assert (dest.enabled, dest.disabled_reason, dest.owner_review_required) == (False, TRANSFER, True)
    assert messages == ["0 destinations enabled."]
    notify.assert_not_called()


def test_admin_disable_of_a_destination_under_review_sends_no_notice(
    organization: Organization,
    notify: MagicMock,
    django_capture_on_commit_callbacks: CaptureOnCommit,
) -> None:
    dest = _org_dest(organization)
    with django_capture_on_commit_callbacks(execute=True):
        org_destinations.disable_for_ownership_transfer(organization)
    assert _reason_codes(notify) == ["ownership_transfer"]
    notify.reset_mock()

    with django_capture_on_commit_callbacks(execute=True):
        destination_service.disable_by_admin(_reload(dest))

    notify.assert_not_called()  # Already off and under review: no "disabled by an admin" notice.
    dest = _reload(dest)
    assert (dest.disabled_reason, dest.owner_review_required) == (ADMIN, True)


def test_admin_disable_then_lift_goes_back_to_owner_review(
    organization: Organization,
    notify: MagicMock,
    django_capture_on_commit_callbacks: CaptureOnCommit,
) -> None:
    dest = _org_dest(organization, enabled=False, disabled_reason="gone: HTTP 404")
    org_destinations.disable_for_ownership_transfer(organization)

    with django_capture_on_commit_callbacks(execute=True):
        destination_service.disable_by_admin(_reload(dest))
    assert notify.call_count == 0  # Already off and under review: no "disabled by an admin" notice.

    with django_capture_on_commit_callbacks(execute=True):
        result = destination_service.enable_by_admin(_reload(dest))

    assert result is AdminEnableResult.OWNER_REVIEW
    dest = _reload(dest)
    assert (dest.enabled, dest.disabled_reason, dest.owner_review_required) == (False, TRANSFER, True)
    assert _reason_codes(notify) == ["ownership_transfer"]


def test_admin_disable_of_a_free_destination_still_notifies(
    organization: Organization,
    notify: MagicMock,
    django_capture_on_commit_callbacks: CaptureOnCommit,
) -> None:
    dest = _org_dest(organization)

    with django_capture_on_commit_callbacks(execute=True):
        destination_service.disable_by_admin(dest)

    assert _reason_codes(notify) == ["other"]


def test_admin_enable_of_an_operator_destination_is_unaffected() -> None:
    dest = make_destination(enabled=False, disabled_reason=ADMIN)

    assert destination_service.enable_by_admin(dest) is AdminEnableResult.ENABLED
    assert _reload(dest).enabled is True


# --- impersonation -------------------------------------------------------------------------------------------


def test_impersonated_owner_cannot_enable_a_destination_under_review(
    organization: Organization, superuser: RevelUser, settings: t.Any
) -> None:
    """Guard: the route's ``NotImpersonated`` permission refuses the session before the review check runs.

    This passes without the marker. The marker rule itself is covered at service level by the staff and test-send
    tests above.
    """
    settings.WEBHOOKS_ORG_ENABLED = True
    settings.DISABLE_THROTTLING = True
    dest = _org_dest(organization)
    org_destinations.disable_for_ownership_transfer(organization)

    result = impersonated_client(organization.owner, superuser).post(
        f"/api/organization-admin/{organization.slug}/webhooks/destinations/{dest.pk}/enable"
    )

    assert result.status_code == 403
    assert result.json()["code"] == "impersonated_session"
    assert _reload(dest).enabled is False


# --- the change form uses the locked path --------------------------------------------------------------------


@pytest.mark.parametrize(("start_enabled", "service_name"), [(True, "disable_by_admin"), (False, "enable_by_admin")])
@NO_MANIFEST_STORAGE
def test_change_form_toggle_uses_the_locked_service(
    client: Client, superuser: RevelUser, start_enabled: bool, service_name: str
) -> None:
    dest = make_destination(event_types=["user.registered"], enabled=start_enabled)
    delivery = make_delivery(dest)
    client.force_login(superuser)

    with patch.object(destination_service, service_name, wraps=getattr(destination_service, service_name)) as spy:
        response = _post(client, dest, enabled="" if start_enabled else "on")

    assert response.status_code == 302
    spy.assert_called_once()
    dest = _reload(dest)
    assert dest.enabled is (not start_enabled)
    if start_enabled:
        assert dest.disabled_reason == ADMIN
        delivery.refresh_from_db()
        assert delivery.status == Delivery.Status.SKIPPED


def test_change_form_reads_the_wanted_value_before_the_lock_reload() -> None:
    """``lock_enabled_state`` overwrites ``obj.enabled`` from the database: the wanted value must be read first."""
    dest = make_destination(event_types=["user.registered"], enabled=True)
    stale = _reload(dest)
    Destination.objects.filter(pk=dest.pk).update(enabled=False, disabled_reason="gone: HTTP 404")
    model_admin = DestinationAdmin(Destination, admin.site)
    form = MagicMock(changed_data=["enabled"])
    stale.enabled = True  # The form value: keep it enabled.

    model_admin.save_model(RequestFactory().post("/"), stale, form, change=True)

    assert _reload(dest).enabled is True


# --- delete vs disable: one lock order -----------------------------------------------------------------------


def _lock_then_write_order(action: t.Callable[[], object], write_table: str, verb: str) -> tuple[int, int]:
    """Return the index of the Destination row lock and of the first ``verb`` on ``write_table``."""
    with CaptureQueriesContext(connection) as ctx:
        action()
    queries = ctx.captured_queries
    lock = next(
        i for i, q in enumerate(queries) if "FOR NO KEY UPDATE" in q["sql"] and '"webhooks_destination"' in q["sql"]
    )
    write = next(i for i, q in enumerate(queries) if verb in q["sql"][:20] and f'"{write_table}"' in q["sql"][:60])
    return lock, write


def test_delete_locks_the_destination_before_it_deletes_the_deliveries(organization: Organization) -> None:
    dest = _org_dest(organization)
    make_delivery(dest)

    lock, write = _lock_then_write_order(
        lambda: org_destinations.delete_destination(dest), "webhooks_delivery", "DELETE"
    )

    assert lock < write
    assert not Destination.objects.filter(pk=dest.pk).exists()


def test_disable_locks_the_destination_before_it_updates_the_deliveries(organization: Organization) -> None:
    dest = _org_dest(organization)
    make_delivery(dest)

    lock, write = _lock_then_write_order(
        lambda: org_destinations.disable_destination(dest), "webhooks_delivery", "UPDATE"
    )

    assert lock < write


def test_transfer_locks_the_destination_before_it_updates_the_deliveries(organization: Organization) -> None:
    dest = _org_dest(organization)
    make_delivery(dest)

    lock, write = _lock_then_write_order(
        lambda: org_destinations.disable_for_ownership_transfer(organization), "webhooks_delivery", "UPDATE"
    )

    assert lock < write


def test_delete_of_a_destination_deleted_meanwhile_is_a_404(organization: Organization) -> None:
    from django.http import Http404

    dest = _org_dest(organization)
    Destination.objects.filter(pk=dest.pk).delete()

    with pytest.raises(Http404), transaction.atomic():
        org_destinations.delete_destination(dest)


# --- migration backfill --------------------------------------------------------------------------------------


def test_migration_backfill_marks_the_transfer_rows_only(organization: Organization) -> None:
    migration = importlib.import_module("webhooks.migrations.0009_mark_owner_review_rows")
    transferred = _org_dest(organization, enabled=False, disabled_reason="disabled after an ownership transfer")
    admin_locked = _org_dest(organization, enabled=False, disabled_reason=ADMIN)
    live = _org_dest(organization)

    migration.mark_transfer_rows(apps, t.cast(t.Any, None))

    assert _reload(transferred).owner_review_required is True
    assert _reload(admin_locked).owner_review_required is False
    assert _reload(live).owner_review_required is False


# --- schema --------------------------------------------------------------------------------------------------


def test_response_schema_exposes_the_marker_and_no_request_schema_accepts_it(organization: Organization) -> None:
    dest = _org_dest(organization)
    org_destinations.disable_for_ownership_transfer(organization)

    assert DestinationSchema.from_orm(_reload(dest)).model_dump()["owner_review_required"] is True
    assert "owner_review_required" not in DestinationUpdateSchema.model_fields
    from webhooks.schema import DestinationCreateSchema

    assert "owner_review_required" not in DestinationCreateSchema.model_fields


# --- rolling deploy: a row without the marker, a row that is enabled with the marker --------------------------


def test_reason_only_transfer_row_is_under_review_without_the_marker(organization: Organization) -> None:
    """A v3.9.0 process knows no marker: its transfer row has the reason only. Staff still cannot enable it."""
    dest = _org_dest(organization, enabled=False, disabled_reason=TRANSFER, owner_review_required=False)
    staff = RevelUser.objects.create_user(username="staff2", email="staff2@example.com", password="x")

    with pytest.raises(OwnerReviewRequiredError):
        org_destinations.enable_destination(_reload(dest), staff)
    with pytest.raises(OwnerReviewRequiredError), patch("webhooks.service.org_destinations.send_test") as send:
        org_destinations.test_destination(_reload(dest), staff)
    send.assert_not_called()

    org_destinations.enable_destination(_reload(dest), organization.owner)

    assert _reload(dest).enabled is True


def test_org_disable_disables_an_enabled_row_with_a_stale_marker(organization: Organization) -> None:
    """An older release enabled the row without clearing the marker. A disable must still work."""
    dest = _org_dest(organization, owner_review_required=True)
    delivery = make_delivery(dest)

    org_destinations.disable_destination(_reload(dest))

    dest = _reload(dest)
    assert (dest.enabled, dest.disabled_reason, dest.owner_review_required) == (
        False,
        "disabled by the organization",
        False,
    )
    delivery.refresh_from_db()
    assert delivery.status == Delivery.Status.SKIPPED


def test_admin_lock_of_a_reason_only_row_keeps_it_under_review(
    organization: Organization, notify: MagicMock, django_capture_on_commit_callbacks: CaptureOnCommit
) -> None:
    """A row an older release wrote (transfer reason, no marker): an admin lock and lift must not enable it."""
    dest = _org_dest(organization, enabled=False, disabled_reason=TRANSFER, owner_review_required=False)

    with django_capture_on_commit_callbacks(execute=True):
        destination_service.disable_by_admin(_reload(dest))
    notify.assert_not_called()  # Already off and under review: no "disabled by an admin" notice.
    dest = _reload(dest)
    assert (dest.disabled_reason, dest.owner_review_required) == (ADMIN, True)

    with django_capture_on_commit_callbacks(execute=True):
        assert destination_service.enable_by_admin(dest) == AdminEnableResult.OWNER_REVIEW
    assert _reason_codes(notify) == ["ownership_transfer"]
    dest = _reload(dest)
    assert (dest.enabled, dest.owner_review_required) == (False, True)


@pytest.mark.parametrize("disable", ["admin", "engine"])
def test_disable_of_an_enabled_row_drops_a_stale_marker(organization: Organization, disable: str) -> None:
    """An older release enabled the row without clearing the marker. Other disables drop it too."""
    from webhooks.service.delivery_outcome import DrainState
    from webhooks.service.delivery_outcome import disable_destination as engine_disable

    dest = _org_dest(organization, owner_review_required=True)
    if disable == "admin":
        destination_service.disable_by_admin(_reload(dest))
    else:
        engine_disable(_reload(dest), "gone: http_410", DrainState())

    dest = _reload(dest)
    assert (dest.enabled, dest.owner_review_required) == (False, False)
    assert under_owner_review(dest) is False


def test_api_field_follows_the_review_rule(organization: Organization) -> None:
    """The response field uses ``under_owner_review``: a reason-only row reads True, an enabled marked row False."""
    reason_only = _org_dest(organization, enabled=False, disabled_reason=TRANSFER, owner_review_required=False)
    stale = _org_dest(organization, owner_review_required=True)

    assert DestinationSchema.from_orm(_reload(reason_only)).owner_review_required is True
    assert DestinationSchema.from_orm(_reload(stale)).owner_review_required is False


def test_transfer_disables_an_enabled_row_with_a_stale_marker_and_notifies(
    organization: Organization, notify: MagicMock, django_capture_on_commit_callbacks: CaptureOnCommit
) -> None:
    dest = _org_dest(organization, owner_review_required=True)

    with django_capture_on_commit_callbacks(execute=True):
        assert org_destinations.disable_for_ownership_transfer(organization) == 1

    dest = _reload(dest)
    assert (dest.enabled, dest.disabled_reason, dest.owner_review_required) == (False, TRANSFER, True)
    assert _reason_codes(notify) == ["ownership_transfer"]


def test_transfer_marks_a_reason_only_row_and_keeps_its_reason(organization: Organization, notify: MagicMock) -> None:
    dest = _org_dest(organization, enabled=False, disabled_reason=TRANSFER, owner_review_required=False)

    assert org_destinations.disable_for_ownership_transfer(organization) == 0

    dest = _reload(dest)
    assert (dest.disabled_reason, dest.owner_review_required) == (TRANSFER, True)
    notify.assert_not_called()


# --- a hidden generic destination sends no owner notice --------------------------------------------------------


def test_admin_lift_to_owner_review_of_a_hidden_generic_destination_sends_no_notice(
    organization: Organization,
    notify: MagicMock,
    settings: t.Any,
    django_capture_on_commit_callbacks: CaptureOnCommit,
) -> None:
    settings.WEBHOOKS_GENERIC_ENABLED = True
    dest = _org_dest(organization, provider=Destination.Provider.GENERIC)
    destination_service.disable_by_admin(dest)
    org_destinations.disable_for_ownership_transfer(organization)
    settings.WEBHOOKS_GENERIC_ENABLED = False
    notify.reset_mock()

    with django_capture_on_commit_callbacks(execute=True):
        result = destination_service.enable_by_admin(_reload(dest))

    assert result is AdminEnableResult.OWNER_REVIEW
    notify.assert_not_called()


def test_admin_disable_of_a_hidden_generic_destination_sends_no_notice(
    organization: Organization,
    notify: MagicMock,
    settings: t.Any,
    django_capture_on_commit_callbacks: CaptureOnCommit,
) -> None:
    settings.WEBHOOKS_GENERIC_ENABLED = False
    dest = _org_dest(organization, provider=Destination.Provider.GENERIC)

    with django_capture_on_commit_callbacks(execute=True):
        destination_service.disable_by_admin(dest)

    assert _reload(dest).disabled_reason == ADMIN
    notify.assert_not_called()


# --- history ---------------------------------------------------------------------------------------------------


def test_transfer_of_one_enabled_destination_writes_one_history_row(organization: Organization) -> None:
    dest = _org_dest(organization)
    before = dest.history.count()

    org_destinations.disable_for_ownership_transfer(organization)

    assert dest.history.count() == before + 1
    latest = dest.history.order_by("-history_date", "-history_id").first()
    assert latest is not None
    assert (latest.enabled, latest.disabled_reason, latest.owner_review_required) == (False, TRANSFER, True)


def test_admin_shows_the_review_rule_not_the_raw_column(organization: Organization) -> None:
    """The admin field follows ``under_owner_review``, like the API."""
    reason_only = _org_dest(organization, enabled=False, disabled_reason=TRANSFER, owner_review_required=False)
    stale = _org_dest(organization, owner_review_required=True)
    model_admin = DestinationAdmin(Destination, admin.site)

    assert model_admin.owner_review(_reload(reason_only)) is True
    assert model_admin.owner_review(_reload(stale)) is False
    operator = make_destination(enabled=False, disabled_reason=TRANSFER, owner_review_required=True)
    assert model_admin.owner_review(_reload(operator)) is False  # Only organization destinations get the review.
