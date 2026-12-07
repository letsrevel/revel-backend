"""Owner notifications for organization webhook destinations (#1682)."""

import typing as t
from unittest.mock import MagicMock, patch

import pytest
from django.utils import translation

from accounts.models import RevelUser
from events.models import Organization
from notifications.enums import NotificationType
from notifications.models import Notification
from notifications.service.templates.registry import get_template
from webhooks.models import Delivery, Destination
from webhooks.owner_review import REASON_OWNERSHIP_TRANSFER
from webhooks.service import org_destinations
from webhooks.service.delivery_outcome import DrainState, disable_destination
from webhooks.service.org_notifications import disabled_reason_code
from webhooks.tests.helpers import SECRET, make_delivery, make_destination

pytestmark = pytest.mark.django_db

SLACK_URL = "https://hooks.slack.com/services/T000/B000/slacksecretXYZ"
NEW_SLACK_URL = "https://hooks.slack.com/services/T111/B111/newsecretXYZ"


@pytest.fixture
def notify() -> t.Iterator[MagicMock]:
    with patch("notifications.service.notification_helpers.notify_org_staff") as mock:
        yield mock


def _create(organization: Organization, url: str = SLACK_URL) -> Destination:
    return org_destinations.create_destination(
        organization,
        name="Alerts",
        provider=Destination.Provider.SLACK,
        event_types=[],
        credentials={"url": url},
    )


def _assert_clean(context: dict[str, t.Any]) -> None:
    blob = repr(context)
    for secret in (SECRET, "slacksecretXYZ", "newsecretXYZ", "https://"):
        assert secret not in blob.replace(context["action_url"], "")


def test_create_notifies_owner_once(
    organization: Organization, notify: MagicMock, django_capture_on_commit_callbacks: t.Any
) -> None:
    with django_capture_on_commit_callbacks(execute=True):
        dest = _create(organization)

    notify.assert_called_once()
    kwargs = notify.call_args.kwargs
    assert kwargs["notification_type"] == NotificationType.WEBHOOK_DESTINATION_CHANGED
    assert kwargs["recipients"] == [organization.owner]
    assert kwargs["organization_id"] == organization.pk
    ctx = kwargs["context"]
    assert ctx["action"] == "created"
    assert ctx["destination_name"] == "Alerts"
    assert ctx["provider_label"] == "Slack"
    assert ctx["target_hint"] == dest.target_hint
    assert ctx["action_url"].endswith("/org/test-org/admin/webhooks")
    _assert_clean(ctx)


def test_credentials_change_notifies_target_changed(
    organization: Organization, notify: MagicMock, django_capture_on_commit_callbacks: t.Any
) -> None:
    dest = _create(organization)
    with django_capture_on_commit_callbacks(execute=True):
        assert org_destinations.update_destination(dest, credentials={"url": NEW_SLACK_URL}) is True

    notify.assert_called_once()
    ctx = notify.call_args.kwargs["context"]
    assert notify.call_args.kwargs["notification_type"] == NotificationType.WEBHOOK_DESTINATION_CHANGED
    assert ctx["action"] == "target_changed"
    _assert_clean(ctx)


def test_name_only_update_and_same_credentials_are_silent(
    organization: Organization, notify: MagicMock, django_capture_on_commit_callbacks: t.Any
) -> None:
    dest = _create(organization)
    with django_capture_on_commit_callbacks(execute=True):
        org_destinations.update_destination(dest, name="Renamed")
        org_destinations.update_destination(dest, credentials={"url": SLACK_URL})

    notify.assert_not_called()


def test_auto_disable_org_destination_notifies_owner_once(
    organization: Organization, notify: MagicMock, django_capture_on_commit_callbacks: t.Any
) -> None:
    dest = make_destination(scope=Destination.Scope.ORGANIZATION, organization=organization)
    with django_capture_on_commit_callbacks(execute=True):
        disable_destination(dest, "failing: 15 consecutive failures over 24 h", DrainState())
        disable_destination(dest, "gone: http_410", DrainState())  # already disabled: silent

    notify.assert_called_once()
    kwargs = notify.call_args.kwargs
    assert kwargs["notification_type"] == NotificationType.WEBHOOK_DESTINATION_DISABLED
    assert kwargs["recipients"] == [organization.owner]
    ctx = kwargs["context"]
    assert ctx["reason_code"] == "failing"
    assert "reason" not in ctx
    assert "http_410" not in repr(ctx)
    _assert_clean(ctx)


def test_failed_notice_does_not_fail_the_change(
    organization: Organization, notify: MagicMock, django_capture_on_commit_callbacks: t.Any
) -> None:
    notify.side_effect = RuntimeError("notification backend down")
    with django_capture_on_commit_callbacks(execute=True):
        dest = _create(organization)
    assert Destination.objects.filter(pk=dest.pk).exists()

    delivery = make_delivery(dest)
    state = DrainState()
    with django_capture_on_commit_callbacks(execute=True):
        disable_destination(dest, "gone: http_410", state)
    delivery.refresh_from_db()
    assert delivery.status == Delivery.Status.SKIPPED
    assert state.stop is True
    assert notify.call_count == 2


def test_gone_reason_text(
    organization: Organization, notify: MagicMock, django_capture_on_commit_callbacks: t.Any
) -> None:
    dest = make_destination(scope=Destination.Scope.ORGANIZATION, organization=organization)
    with django_capture_on_commit_callbacks(execute=True):
        disable_destination(dest, "gone: http_404", DrainState())
    assert notify.call_args.kwargs["context"]["reason_code"] == "gone"


def test_operator_destination_auto_disable_is_silent(
    notify: MagicMock, django_capture_on_commit_callbacks: t.Any
) -> None:
    dest = make_destination()
    with django_capture_on_commit_callbacks(execute=True):
        disable_destination(dest, "gone: http_410", DrainState())

    notify.assert_not_called()
    dest.refresh_from_db()
    assert dest.enabled is False


def test_owner_gets_notification_rows(organization: Organization, django_capture_on_commit_callbacks: t.Any) -> None:
    with django_capture_on_commit_callbacks(execute=True):
        _create(organization)

    rows = Notification.objects.filter(notification_type=NotificationType.WEBHOOK_DESTINATION_CHANGED)
    assert [row.user_id for row in rows] == [organization.owner_id]


def test_ownership_transfer_reason_code() -> None:
    assert disabled_reason_code(REASON_OWNERSHIP_TRANSFER) == "ownership_transfer"
    assert disabled_reason_code("disabled by an admin") == "other"


@pytest.mark.usefixtures("generic_on")
def test_rotate_secret_notifies_owner(
    organization: Organization, notify: MagicMock, django_capture_on_commit_callbacks: t.Any
) -> None:
    dest = make_destination(scope=Destination.Scope.ORGANIZATION, organization=organization, provider="generic")
    dest.set_credentials({"url": "https://hooks.example.com/in/abc", "secret": "whsec_old"})
    dest.save()

    with django_capture_on_commit_callbacks(execute=True):
        org_destinations.rotate_secret(dest, organization.owner)

    notify.assert_called_once()
    kwargs = notify.call_args.kwargs
    assert kwargs["notification_type"] == NotificationType.WEBHOOK_DESTINATION_CHANGED
    assert kwargs["recipients"] == [organization.owner]
    assert kwargs["context"]["action"] == "secret_rotated"
    assert "whsec_" not in repr(kwargs["context"])


@pytest.fixture
def generic_on(settings: t.Any) -> None:
    settings.WEBHOOKS_GENERIC_ENABLED = True


@pytest.mark.parametrize(
    "notification_type,context",
    [
        (
            NotificationType.WEBHOOK_DESTINATION_CHANGED,
            {"action": "created", "target_hint": "…/abc"},
        ),
        (
            NotificationType.WEBHOOK_DESTINATION_CHANGED,
            {"action": "target_changed", "target_hint": "…/xyz"},
        ),
        (
            NotificationType.WEBHOOK_DESTINATION_CHANGED,
            {"action": "secret_rotated", "target_hint": "hooks.example.com"},
        ),
        (NotificationType.WEBHOOK_DESTINATION_DISABLED, {"reason_code": "failing"}),
        (NotificationType.WEBHOOK_DESTINATION_DISABLED, {"reason_code": "ownership_transfer"}),
    ],
)
def test_templates_render(
    organization: Organization, notification_type: NotificationType, context: dict[str, t.Any]
) -> None:
    owner: RevelUser = organization.owner
    full = {
        "organization_id": str(organization.pk),
        "organization_name": "Test Organization",
        "destination_name": "Alerts",
        "provider_label": "Slack",
        "action_url": "https://app.example/org/test-org/admin/webhooks",
        "frontend_url": "https://app.example/org/test-org/admin/webhooks",
        **context,
    }
    with translation.override("en"):
        notification = Notification.objects.create(user=owner, notification_type=notification_type, context=full)
        template = get_template(notification_type)

        assert "Alerts" in template.get_email_subject(notification)
        assert template.get_in_app_title(notification)
        html = template.get_email_html_body(notification)
        assert html is not None and "Alerts" in html and "admin/webhooks" in html
        for body in (
            template.get_email_text_body(notification),
            template.get_in_app_body(notification),
            template.get_telegram_body(notification),
        ):
            assert "Alerts" in body and "admin/webhooks" in body
        markers = {
            "secret_rotated": "was replaced",
            "ownership_transfer": "The owner of this organization changed.",
        }
        marker = (
            markers.get(context.get("action", ""))
            or markers.get(context.get("reason_code", ""))
            or context.get("target_hint")
            or "Deliveries failed for more than 24 hours."
        )
        assert marker in html


@pytest.mark.parametrize(
    "reason_code,contact_support",
    [("other", True), ("gone", False), ("failing", False), ("ownership_transfer", False)],
)
def test_closing_sentence_depends_on_the_reason(
    organization: Organization, reason_code: str, contact_support: bool
) -> None:
    context = {
        "organization_name": "Test Organization",
        "destination_name": "Alerts",
        "provider_label": "Slack",
        "action_url": "https://app.example/org/test-org/admin/webhooks",
        "reason_code": reason_code,
    }
    with translation.override("en"):
        notification = Notification.objects.create(
            user=organization.owner, notification_type=NotificationType.WEBHOOK_DESTINATION_DISABLED, context=context
        )
        template = get_template(NotificationType.WEBHOOK_DESTINATION_DISABLED)
        bodies = (template.get_in_app_body(notification), template.get_email_text_body(notification))
    for body in bodies:
        assert ("Contact Revel support" in body) is contact_support
        assert ("then enable the destination again" in body) is not contact_support


def test_notice_goes_to_the_owner_at_send_time(
    organization: Organization,
    notify: MagicMock,
    django_capture_on_commit_callbacks: t.Any,
    django_user_model: type[RevelUser],
) -> None:
    """A transfer that committed after the request loaded the organization: the new owner gets the notice."""
    dest = Destination.objects.select_related("organization").get(pk=_create(organization).pk)
    new_owner = django_user_model.objects.create_user(username="later_owner", email="lo@example.com", password="x")
    Organization.objects.filter(pk=organization.pk).update(owner=new_owner)  # dest.organization is now stale.
    notify.reset_mock()

    with django_capture_on_commit_callbacks(execute=True):
        org_destinations.update_destination(dest, credentials={"url": SLACK_URL + "X"}, actor=new_owner)

    notify.assert_called_once()
    assert notify.call_args.kwargs["recipients"] == [new_owner]


def test_notice_for_an_organization_deleted_meanwhile_is_dropped(
    organization: Organization, notify: MagicMock, django_capture_on_commit_callbacks: t.Any
) -> None:
    dest = _create(organization)
    notify.reset_mock()

    with (
        patch("common.utils.logger") as log,
        patch("webhooks.service.org_notifications.logger") as skip_log,
        django_capture_on_commit_callbacks(execute=True),
    ):
        disable_destination(dest, "gone: http_404", DrainState())
        Organization.objects.filter(pk=organization.pk).delete()

    notify.assert_not_called()
    log.error.assert_not_called()  # A normal race, not a failed notice.
    skip_log.info.assert_called_once_with("webhooks_owner_notification_skipped", organization_id=str(organization.pk))
