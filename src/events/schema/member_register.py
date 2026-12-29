"""Schemas for the membership register API (#1319)."""

import typing as t
from datetime import date
from uuid import UUID

from django.utils import timezone
from ninja import ModelSchema, Schema
from pydantic import AwareDatetime, EmailStr, Field, field_validator

from common.schema import OffsetBoundedDatetime
from events.models import (
    MembershipRecord,
    MembershipRecordAcceptanceMethod,
    MembershipRecordEndedReason,
    MembershipRecordInviteStatus,
    MembershipRecordKind,
    MembershipRecordLinkMethod,
    MembershipRecordSource,
    MembershipSubscription,
    OrganizationMember,
    RegisterMatchReason,
)
from events.service import member_register_linking as linking
from events.service.name_check import register_name_check_pending

from .checkbox import RegisterCheckboxAnswerSchema

_FULL_NAME_MAX = 255


def _clean_full_name(value: str | None) -> str | None:
    """Strip and reject blank names (``None`` passes through; callers decide whether it is allowed)."""
    if value is None:
        return None
    value = value.strip()
    if not value:
        raise ValueError("Name cannot be blank.")
    return value


class RegisterSubscriptionSummarySchema(Schema):
    """The linked account's live subscription, as shown on a register row."""

    id: UUID
    status: MembershipSubscription.SubscriptionStatus
    plan_name: str
    current_period_end: AwareDatetime | None = None
    cancel_at_period_end: bool


def _shows_access_state(obj: MembershipRecord) -> bool:
    """Linked, open, standard entries show the account's access state; unlinked ones only their own subscription."""
    if obj.user_id is None and obj.merged_into_id is not None:
        return False
    return obj.valid_until is None and obj.kind == MembershipRecord.Kind.STANDARD


class MembershipRecordSchema(ModelSchema):
    """A register entry. ``source == backfill`` means the dates are approximate."""

    user_id: UUID | None = None
    tier_id: UUID | None = None
    event_id: UUID | None = None
    ticket_id: UUID | None = None
    kind: MembershipRecordKind
    source: MembershipRecordSource
    ended_reason: MembershipRecordEndedReason | None = None
    valid_from: AwareDatetime
    valid_until: AwareDatetime | None = None
    accepted_at: AwareDatetime | None = None
    # ``check_in_staff``: staff told the person; it does not say that the person read the texts (#2072).
    acceptance_method: MembershipRecordAcceptanceMethod | None = None
    created_at: AwareDatetime
    has_account: bool
    invited_at: AwareDatetime | None = None
    invite_status: MembershipRecordInviteStatus
    can_invite: bool
    invite_blocked_reason: str | None = None
    has_duplicate_claim: bool
    merged_into_id: UUID | None = None
    linked_via: MembershipRecordLinkMethod | None = None
    linked_at: AwareDatetime | None = None
    has_note: bool
    is_current: bool
    member_status: OrganizationMember.MembershipStatus | None = None
    subscription: RegisterSubscriptionSummarySchema | None = None
    name_check_pending: bool = Field(
        description="The name in this unlinked entry is similar to a name on the blacklist."
    )

    class Meta:
        model = MembershipRecord
        fields = ["id", "full_name", "email", "tier_name", "questionnaire_name"]

    @staticmethod
    def resolve_has_note(obj: MembershipRecord) -> bool:
        """Whether staff keep a private note on this entry (annotated in lists, one query otherwise)."""
        annotated = getattr(obj, "note_exists", None)
        if annotated is not None:
            return bool(annotated)
        flag = MembershipRecord.objects.filter(pk=obj.pk).with_note_flag().values_list("note_exists", flat=True).first()  # type: ignore[misc]  # queryset annotation
        return bool(flag)

    @staticmethod
    def resolve_has_account(obj: MembershipRecord) -> bool:
        """Whether the person still has an account."""
        return obj.user_id is not None

    @staticmethod
    def resolve_member_status(obj: MembershipRecord) -> OrganizationMember.MembershipStatus | None:
        """The account's access-row status; only for linked, open, standard entries."""
        if obj.user_id is None or not _shows_access_state(obj):
            return None
        if hasattr(obj, "access_member_status"):
            return obj.access_member_status  # type: ignore[no-any-return]
        status = OrganizationMember.objects.filter(organization_id=obj.organization_id, user_id=obj.user_id)
        return status.values_list("status", flat=True).first()  # type: ignore[return-value]

    @staticmethod
    def resolve_subscription(obj: MembershipRecord) -> RegisterSubscriptionSummarySchema | None:
        """The account's non-terminal subscription; only for linked, open, standard entries."""
        if not _shows_access_state(obj):
            return None
        if hasattr(obj, "access_sub_status"):
            annotated = t.cast(t.Any, obj)  # queryset annotations from ``with_access_state``
            if annotated.access_sub_status is None:
                return None
            return RegisterSubscriptionSummarySchema(
                id=annotated.access_sub_id,
                status=MembershipSubscription.SubscriptionStatus(annotated.access_sub_status),
                plan_name=annotated.access_sub_plan_name,
                current_period_end=annotated.access_sub_period_end,
                cancel_at_period_end=annotated.access_sub_cancel_at_period_end,
            )
        owned = (
            MembershipSubscription.objects.owned_by_record(obj.pk)
            if obj.user_id is None
            else MembershipSubscription.objects.filter(organization_id=obj.organization_id, user_id=obj.user_id)
        )
        sub = (
            owned.select_related("plan")
            .exclude(status__in=MembershipSubscription.TERMINAL_STATUSES)
            .order_by("-created_at")
            .first()
        )
        if sub is None:
            return None
        return RegisterSubscriptionSummarySchema(
            id=sub.pk,
            status=MembershipSubscription.SubscriptionStatus(sub.status),
            plan_name=sub.plan.name,
            current_period_end=sub.current_period_end,
            cancel_at_period_end=sub.cancel_at_period_end,
        )

    @staticmethod
    def resolve_name_check_pending(obj: MembershipRecord) -> bool:
        """From the name that staff typed; it does not depend on any account."""
        return register_name_check_pending(obj)

    @staticmethod
    def resolve_is_current(obj: MembershipRecord) -> bool:
        """Whether the entry covers the present moment (not revoked, not merged, started, not yet ended)."""
        now = timezone.now()
        return (
            obj.ended_reason != MembershipRecord.EndedReason.REVOKED
            and obj.merged_into_id is None
            and obj.valid_from <= now
            and (obj.valid_until is None or now < obj.valid_until)
        )

    @staticmethod
    def resolve_has_duplicate_claim(obj: MembershipRecord) -> bool:
        """Whether a claimant who already holds an open membership tried to link this entry (staff reconcile)."""
        return obj.duplicate_claimant_id is not None

    @staticmethod
    def resolve_invite_status(obj: MembershipRecord) -> MembershipRecordInviteStatus:
        """Not invited, invited (link sent, unclaimed) or linked to an account."""
        return obj.invite_status

    @staticmethod
    def resolve_can_invite(obj: MembershipRecord) -> bool:
        """Whether a staff invite would be accepted for this entry."""
        return linking.invite_blocked_reason(obj) is None

    @staticmethod
    def resolve_invite_blocked_reason(obj: MembershipRecord) -> str | None:
        """Why the entry cannot be invited (translated), or null when it can."""
        return linking.invite_blocked_reason(obj)


class MembershipRecordDetailSchema(MembershipRecordSchema):
    """One register entry, with its copy of the checkbox answers behind a day membership (#2071)."""

    accepted_checkboxes: list[RegisterCheckboxAnswerSchema]


class MembershipRecordCreateSchema(Schema):
    """Manually add an account-less register entry (linking to an account is a separate step)."""

    full_name: str = Field(..., min_length=1, max_length=_FULL_NAME_MAX)
    email: EmailStr | None = None
    tier_id: UUID
    valid_from: OffsetBoundedDatetime
    valid_until: OffsetBoundedDatetime | None = None

    @field_validator("full_name")
    @classmethod
    def _strip_name(cls, value: str) -> str:
        return t.cast(str, _clean_full_name(value))


class MembershipRecordUpdateSchema(Schema):
    """Partial update of a register entry. Explicit null is rejected for required columns."""

    full_name: str | None = Field(default=None, max_length=_FULL_NAME_MAX)
    email: EmailStr | None = None
    tier_id: UUID | None = None
    valid_from: OffsetBoundedDatetime | None = None
    valid_until: OffsetBoundedDatetime | None = None

    @field_validator("full_name", "tier_id", "valid_from")
    @classmethod
    def _not_null(cls, value: t.Any) -> t.Any:
        if value is None:
            raise ValueError("This field cannot be null.")
        return value

    @field_validator("full_name")
    @classmethod
    def _strip_name(cls, value: str) -> str | None:
        return _clean_full_name(value)


class MembershipRecordEndSchema(Schema):
    """End a register entry."""

    reason: MembershipRecordEndedReason
    valid_until: OffsetBoundedDatetime | None = None

    @field_validator("reason")
    @classmethod
    def _allowed_reason(cls, value: MembershipRecordEndedReason) -> MembershipRecordEndedReason:
        if value not in (MembershipRecord.EndedReason.CANCELLED, MembershipRecord.EndedReason.REMOVED):
            raise ValueError("Reason must be 'cancelled' or 'removed'.")
        return value


class MemberRegisterExportRequestSchema(Schema):
    """Export the register, optionally only the entries active on a calendar day in the organization's timezone."""

    active_on: date | None = Field(None, lt=date.max)  # the next day must exist
    include_merged: bool = Field(
        False, description="Include entries absorbed by a merge (default: hidden). Ignored with `active_on`."
    )


class MemberRegisterBulkInviteResultSchema(Schema):
    """How many records a bulk invitation reached."""

    invited: int


class MemberRegisterInvitePreviewSchema(Schema):
    """What an invitation link is for, shown before the person logs in or registers."""

    organization_name: str
    organization_slug: str
    full_name: str


class MemberRegisterInviteClaimSchema(Schema):
    """The record that was linked to the claimant's account."""

    organization_slug: str
    record_id: UUID


class MemberRegisterInviteClaimErrorSchema(Schema):
    """A refused claim. Branch on ``code``; ``detail`` is translated and must never be matched on.

    ``already_member`` (409): the claimant already has an open standard membership here.
    ``not_started`` (409): the entry starts in the future.
    """

    detail: str
    code: t.Literal["already_member", "not_started"]


class MemberRegisterMergeSchema(Schema):
    """Merge another entry into this one."""

    absorbed_record_id: UUID


class RegisterMatchSchema(Schema):
    """An unlinked register entry that may be the applicant."""

    record: MembershipRecordSchema
    reasons: list[RegisterMatchReason]


class PossibleDuplicateSchema(Schema):
    """An unlinked register entry that may be the same person as a linked one."""

    unlinked: MembershipRecordSchema
    linked: MembershipRecordSchema
    reasons: list[RegisterMatchReason]
