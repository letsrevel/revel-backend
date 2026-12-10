"""Render tests for MEMBERSHIP_JOINED and the reworded MEMBERSHIP_REQUEST_CREATED notices (#1807)."""

import typing as t

import pytest
from django.utils import translation

from accounts.models import RevelUser
from notifications.enums import NotificationType
from notifications.models import Notification
from notifications.service.templates.membership_templates import (
    MembershipJoinedTemplate,
    MembershipRequestCreatedTemplate,
)
from notifications.tests.conftest import _create_notification_for_test

pytestmark = pytest.mark.django_db

URL = "https://example.com/org/acme/admin/members"
TEMPLATE_FOR = {
    NotificationType.MEMBERSHIP_JOINED: MembershipJoinedTemplate,
    NotificationType.MEMBERSHIP_REQUEST_CREATED: MembershipRequestCreatedTemplate,
}


def _joined(user: RevelUser, **extra: t.Any) -> Notification:
    context: dict[str, t.Any] = {
        "organization_id": "org-1",
        "organization_name": "Acme Club",
        "member_id": "m-1",
        "member_name": "Sam Member",
        "member_email": "sam@example.com",
        "tier_name": "Gold",
        "plan_name": "Annual",
        "application_id": "app-1",
        "frontend_url": URL,
    }
    context.update(extra)
    return _create_notification_for_test(user, NotificationType.MEMBERSHIP_JOINED, context)


def _applied(user: RevelUser, **extra: t.Any) -> Notification:
    context: dict[str, t.Any] = {
        "request_id": "r-1",
        "organization_id": "org-1",
        "organization_name": "Acme Club",
        "requester_id": "u-1",
        "requester_name": "Sam Applicant",
        "requester_email": "sam@example.com",
        "frontend_url": URL,
    }
    context.update(extra)
    return _create_notification_for_test(user, NotificationType.MEMBERSHIP_REQUEST_CREATED, context)


def _bodies(notification: Notification) -> dict[str, str]:
    template = TEMPLATE_FOR[NotificationType(notification.notification_type)]()
    with translation.override("en"):
        return {
            "html": template.get_email_html_body(notification) or "",
            "txt": template.get_email_text_body(notification),
            "in_app": template.get_in_app_body(notification),
            "telegram": template.get_telegram_body(notification),
        }


@pytest.mark.parametrize("channel", ["html", "txt", "in_app", "telegram"])
def test_joined_renders_text_and_members_link(regular_user: RevelUser, channel: str) -> None:
    body = _bodies(_joined(regular_user))[channel]

    assert "Sam Member" in body
    assert "Acme Club" in body
    assert "(Gold)" in body
    assert "joined" in body
    assert "View Members" in body
    assert URL in body
    assert "Review" not in body


def test_joined_omits_tier_parentheses_and_plan_when_unset(regular_user: RevelUser) -> None:
    bodies = _bodies(_joined(regular_user, tier_name="", plan_name=None))

    for body in bodies.values():
        assert "joined" in body
        assert "()" not in body
        assert "None" not in body
        assert "Plan:" not in body


def test_joined_shows_plan_when_set(regular_user: RevelUser) -> None:
    for body in _bodies(_joined(regular_user)).values():
        assert "Annual" in body


def test_joined_telegram_escapes_markdown_in_names(regular_user: RevelUser) -> None:
    body = _bodies(_joined(regular_user, member_name="*bold*_it_[x](http://evil)", organization_name="A*B"))["telegram"]

    assert "*bold*_it_[x](http://evil)" not in body
    assert "\\*bold\\*" in body
    assert "A\\*B" in body


def test_joined_titles(regular_user: RevelUser) -> None:
    notification = _joined(regular_user)
    template = MembershipJoinedTemplate()
    with translation.override("en"):
        assert template.get_in_app_title(notification) == "Sam Member joined Acme Club"
        assert template.get_email_subject(notification) == "New member: Acme Club"


@pytest.mark.parametrize("channel", ["html", "txt", "in_app", "telegram"])
def test_application_notice_says_applied_and_waiting(regular_user: RevelUser, channel: str) -> None:
    body = _bodies(_applied(regular_user))[channel]

    assert "Sam Applicant" in body
    assert "applied to join" in body
    assert "waiting for your review" in body
    assert "requested to join" not in body
    assert "Review" in body
    assert URL in body


def test_application_notice_titles(regular_user: RevelUser) -> None:
    notification = _applied(regular_user)
    template = MembershipRequestCreatedTemplate()
    with translation.override("en"):
        assert template.get_in_app_title(notification) == (
            "Sam Applicant applied to join Acme Club and is waiting for your review"
        )
        assert template.get_email_subject(notification) == "New membership application: Acme Club"


def test_application_telegram_escapes_markdown_in_names(regular_user: RevelUser) -> None:
    body = _bodies(_applied(regular_user, requester_name="*bold*"))["telegram"]

    assert "\\*bold\\*" in body
