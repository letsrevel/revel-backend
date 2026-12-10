"""Staff notices for a membership application (#1807).

Each helper registers its dispatch with ``transaction.on_commit``, so call it inside the
request transaction. Both send one notice to the staff with ``manage_members``.
"""

import structlog
from django.db import transaction

from events.models import OrganizationMember, OrganizationMembershipRequest
from events.utils.frontend_urls import frontend_base_url_for
from notifications.enums import NotificationType
from notifications.membership_context_schemas import MembershipJoinedContext
from notifications.service.notification_helpers import notify_org_staff

logger = structlog.get_logger(__name__)


def notify_membership_request_created(application: OrganizationMembershipRequest) -> None:
    """Tell the org staff that a person applied and the application waits for a decision."""

    def send() -> None:
        organization = application.organization
        requester = application.user
        frontend_url = f"{frontend_base_url_for(organization)}/org/{organization.slug}/admin/members?tab=requests"
        notified = notify_org_staff(
            organization_id=organization.id,
            notification_type=NotificationType.MEMBERSHIP_REQUEST_CREATED,
            context={
                "request_id": str(application.id),
                "organization_id": str(organization.id),
                "organization_name": organization.name,
                "requester_id": str(requester.id),
                "requester_name": requester.display_name,
                "requester_email": requester.email,
                "request_message": application.message or "",
                "tier_name": application.tier.name if application.tier else None,
                "plan_name": application.plan.name if application.plan else None,
                "plan_payment_method": application.plan.payment_method if application.plan else None,
                "frontend_url": frontend_url,
            },
            sender=notify_membership_request_created,
        )
        logger.info(
            "membership_request_notifications_sent",
            request_id=str(application.id),
            organization_id=str(organization.id),
            recipient_count=notified,
        )

    transaction.on_commit(send)


def notify_membership_joined(application: OrganizationMembershipRequest, member: OrganizationMember) -> None:
    """Tell the org staff that an application completed and the person is now a member."""

    def send() -> None:
        organization = application.organization
        user = member.user
        context: MembershipJoinedContext = {
            "organization_id": str(organization.id),
            "organization_name": organization.name,
            "member_id": str(member.id),
            "member_name": user.display_name,
            "member_email": user.email,
            "tier_name": member.tier.name if member.tier else "",
            "plan_name": application.plan.name if application.plan else None,
            "application_id": str(application.id),
            "frontend_url": f"{frontend_base_url_for(organization)}/org/{organization.slug}/admin/members",
        }
        notified = notify_org_staff(
            organization_id=organization.id,
            notification_type=NotificationType.MEMBERSHIP_JOINED,
            context=context,
            sender=notify_membership_joined,
        )
        logger.info(
            "membership_joined_notifications_sent",
            application_id=str(application.id),
            organization_id=str(organization.id),
            recipient_count=notified,
        )

    transaction.on_commit(send)
