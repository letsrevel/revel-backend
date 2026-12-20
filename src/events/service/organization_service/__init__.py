"""Organization service.

This package groups the organization app's service functions by concern
(lifecycle, membership, tokens, contact). Every public symbol is re-exported
here so the historical ``from events.service import organization_service``
import path (and ``organization_service.<name>`` access) keeps working.
"""

from events.service.organization_service.contact import (
    create_and_send_contact_email_verification,
    create_contact_message,
    update_contact_email,
    validate_contact_method,
    verify_contact_email,
)
from events.service.organization_service.lifecycle import (
    MEMBERSHIP_POLICY_MANAGE_SUBSCRIPTIONS_MESSAGE,
    REVENUE_CADENCE_OWNER_ONLY_MESSAGE,
    build_admin_detail,
    create_organization,
    delete_organization,
    lock_user_and_check_can_own,
    locked_owner_id,
    preview_brand_theme,
    update_branding,
    update_organization,
)
from events.service.organization_service.member_invitations import (
    has_relationship,
    invite_member,
    list_pending_invitations,
    require_relationship,
    revoke_invitation,
)
from events.service.organization_service.membership import (
    add_staff,
    approve_membership_request,
    create_membership_request,
    create_membership_tier,
    lock_live_subscriptions,
    reject_membership_request,
    remove_member,
    remove_staff,
    reorder_membership_tiers,
    update_member,
    update_membership_tier,
    update_staff_permissions,
    validate_membership_questionnaire,
)
from events.service.organization_service.membership_tier_delete import (
    delete_membership_tier,
    lock_membership_tiers_for_bulk_delete,
)
from events.service.organization_service.tokens import (
    GRANT_INVARIANT_MESSAGE,
    MEMBERSHIP_TIER_REQUIRED_MESSAGE,
    STAFF_GRANT_FORBIDDEN_MESSAGE,
    OrgTokenRejection,
    claim_invitation,
    create_organization_token,
    create_organization_token_from_payload,
    delete_organization_token,
    get_org_token_rejection_reason,
    get_organization_token,
    list_organization_tokens,
    update_organization_token,
)

__all__ = [
    "GRANT_INVARIANT_MESSAGE",
    "MEMBERSHIP_POLICY_MANAGE_SUBSCRIPTIONS_MESSAGE",
    "MEMBERSHIP_TIER_REQUIRED_MESSAGE",
    "REVENUE_CADENCE_OWNER_ONLY_MESSAGE",
    "STAFF_GRANT_FORBIDDEN_MESSAGE",
    "OrgTokenRejection",
    "add_staff",
    "approve_membership_request",
    "build_admin_detail",
    "claim_invitation",
    "create_and_send_contact_email_verification",
    "create_contact_message",
    "create_membership_request",
    "create_membership_tier",
    "create_organization",
    "create_organization_token",
    "create_organization_token_from_payload",
    "delete_membership_tier",
    "delete_organization",
    "delete_organization_token",
    "get_org_token_rejection_reason",
    "get_organization_token",
    "has_relationship",
    "invite_member",
    "lock_membership_tiers_for_bulk_delete",
    "list_organization_tokens",
    "list_pending_invitations",
    "lock_live_subscriptions",
    "lock_user_and_check_can_own",
    "locked_owner_id",
    "preview_brand_theme",
    "reject_membership_request",
    "remove_member",
    "remove_staff",
    "reorder_membership_tiers",
    "require_relationship",
    "revoke_invitation",
    "update_branding",
    "update_contact_email",
    "update_member",
    "update_membership_tier",
    "update_organization",
    "update_organization_token",
    "update_staff_permissions",
    "validate_contact_method",
    "validate_membership_questionnaire",
    "verify_contact_email",
]
