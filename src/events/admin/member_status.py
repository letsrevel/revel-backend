"""A member status or tier change in the Django admin does what ``update_member`` does in the API (#2151).

Both admin pages of a member use this module: the member page, and the member rows of the organization page.
Lock order: organization (ban; always on the organization page), then the live subscriptions, then the member rows.
This module must not import from ``events.admin``.
"""

import typing as t
from uuid import UUID

import structlog
from django import forms
from django.contrib import admin, messages
from django.db import transaction
from django.http import HttpRequest, HttpResponseRedirect
from ninja.errors import HttpError

from events import models
from events.exceptions import SubscriptionPlanChangeRefusedError
from events.service import organization_service

logger = structlog.get_logger(__name__)

Status = models.OrganizationMember.MembershipStatus


class MemberMovedError(Exception):
    """A member row got another user or organization between its load and its lock."""

    message = "The member was moved meanwhile. Reload the page and try again."


# The refusals of a member change that have a message for the person who makes it.
REFUSALS = (HttpError, SubscriptionPlanChangeRefusedError, MemberMovedError)


class MemberEdit(t.NamedTuple):
    """The status and tier that the admin edited, as the arguments of ``update_member``."""

    status: str | None
    tier: models.MembershipTier | None
    clear_tier: bool


class DeferredPause(t.NamedTuple):
    """A row of the organization page that is paused after the page commits, with its user and status at the commit."""

    member_pk: UUID
    user_id: UUID
    stored_status: str
    label: str


def _member_edit(form: forms.BaseForm) -> MemberEdit:
    data, changed = form.cleaned_data, form.changed_data
    tier = data.get("tier") if "tier" in changed else None
    return MemberEdit(data.get("status") if "status" in changed else None, tier, "tier" in changed and tier is None)


def _as_uuid(value: t.Any) -> UUID | None:
    try:
        return UUID(str(value))
    except ValueError:
        return None


def lock_row_subscriptions(rows: t.Iterable[tuple[t.Any, t.Any]]) -> None:
    """Lock the live subscriptions of the ``(user_id, organization_id)`` pairs of member rows, in one query.

    A value that is not a valid UUID is skipped: the field of the form shows its own error.
    """
    pairs = ((_as_uuid(user_id), _as_uuid(organization_id)) for user_id, organization_id in rows)
    organization_service.lock_live_subscriptions_of(
        [(user_id, organization_id) for user_id, organization_id in pairs if user_id and organization_id]
    )


def remove_members(loaded: dict[UUID, tuple[UUID, UUID]]) -> list[models.OrganizationMember]:
    """Remove members as ``remove_member`` does, so that their live subscriptions end too (#2152).

    Args:
        loaded: Member pk to ``(user_id, organization_id)``, as the caller read them without a lock.

    Returns:
        The removed members with their stored values. A row that was already gone is absent.

    Raises:
        MemberMovedError: A stored pair differs from the loaded one. Nothing is written.
    """
    with transaction.atomic():
        lock_row_subscriptions(loaded.values())
        members = list(
            models.OrganizationMember.objects.select_for_update(of=("self",))
            .select_related("user", "organization")
            .filter(pk__in=loaded)
            .order_by("pk")
        )
        # The subscriptions of another pair are not locked, and a lock after the member would invert the lock order.
        if any((member.user_id, member.organization_id) != loaded[member.pk] for member in members):
            raise MemberMovedError
        for member in members:
            organization_service.remove_member(member.organization, member.user)
    return members


def move_refusals(form: forms.ModelForm, locked: dict[str, t.Any]) -> dict[str, str]:  # type: ignore[type-arg]
    """Refuse to move a member row while the stored member has a live subscription (#2153).

    Call it after the member row is locked: a subscription can commit between the subscription locks and that lock.

    Args:
        form: A clean form of an existing member, whose stale check passed.
        locked: The stored values of the locked member row, by field name.

    Returns:
        Field name to message. Empty when the edit does not move the member, or may move it.
    """
    moved = [name for name in ("user", "organization") if name in form.changed_data]
    if not moved:
        return {}
    live = models.MembershipSubscription.objects.filter(
        user_id=locked["user"],
        # The inline does not guard ``organization``: there it is the one of the page.
        organization_id=locked.get("organization", form.instance.organization_id),
    ).exclude(status__in=models.MembershipSubscription.TERMINAL_STATUSES)
    if not live.exists():
        return {}
    message = "This member has a live subscription. End the subscription first, then change the {}."
    return {name: message.format(name) for name in moved}


def refusal_of(form: forms.ModelForm, locked: dict[str, t.Any]) -> str | None:  # type: ignore[type-arg]
    """The message with which ``update_member`` refuses the edit of the form, or None.

    Args:
        form: A clean form of an existing member, whose stale check passed.
        locked: The stored values of the locked member row, by field name.
    """
    if not {"status", "tier"} & set(form.changed_data):
        return None
    edit = _member_edit(form)
    # The stored status and tier, with the user and organization that the row has when ``update_member`` runs.
    member = models.OrganizationMember(
        pk=form.instance.pk,
        user=form.cleaned_data.get("user") or form.instance.user,
        organization=form.cleaned_data.get("organization") or form.instance.organization,
        status=locked["status"],
        tier_id=locked["tier"],
    )
    try:
        organization_service.refuse_member_update(
            member,
            status=t.cast("models.OrganizationMember.MembershipStatus | None", edit.status),
            tier=edit.tier,
            clear_tier=edit.clear_tier,
            by_platform_admin=True,
        )
    except REFUSALS as error:
        return str(error.message)
    return None


def save_member_edit(form: forms.ModelForm, *, defer_pause: bool = False) -> str | None:  # type: ignore[type-arg]
    """Save an existing member: a status or tier edit goes through ``update_member``.

    Args:
        form: The valid form of the member. Its instance has the posted values.
        defer_pause: Do not pause here, because a pause calls Stripe. The caller pauses after its commit.
            The other edits of the form are saved here, so they stay if that pause fails.

    Returns:
        The stored status of the member when the caller must pause it after the commit, else None.
    """
    if not form.changed_data:
        return None
    member = t.cast(models.OrganizationMember, form.instance)
    edit = _member_edit(form)
    stored_status, stored_tier_id = models.OrganizationMember.objects.values_list("status", "tier_id").get(pk=member.pk)
    # The receivers read the status of the instance: it must be the stored one until ``update_member`` changes it.
    member.status = stored_status
    fields: list[str] = [name for name in ("user", "organization") if name in form.changed_data]
    # A move to another organization takes the edited tier with it: the model refuses the tier of the old one.
    if "organization" in fields and "tier" in form.changed_data:
        fields.append("tier")
    else:
        member.tier_id = stored_tier_id
    if fields:
        member.save(update_fields=[*fields, "updated_at"])
    deferred = defer_pause and edit.status == Status.PAUSED
    status = None if deferred else edit.status
    if status is not None or edit.tier is not None or edit.clear_tier:
        organization_service.update_member(
            member,
            status=t.cast("models.OrganizationMember.MembershipStatus | None", status),
            tier=edit.tier,
            clear_tier=edit.clear_tier,
            by_platform_admin=True,
        )
    return stored_status if deferred else None


def pause_on_commit(
    model_admin: admin.ModelAdmin,  # type: ignore[type-arg]
    request: HttpRequest,
    organization: models.Organization,
    pause: DeferredPause,
) -> None:
    """Pause one member of the organization page after its commit, and say how it ended.

    The pause calls Stripe, and the transaction of the page holds the organization lock. Each row has its own
    transaction. No exception leaves the callback, so one failed row does not stop the others. A failed pause leaves
    the status as it was. The other edits of the row are already saved, and the message says so.
    """

    def _pause() -> None:
        committed: list[bool] = []
        try:
            with transaction.atomic():
                transaction.on_commit(lambda: committed.append(True))  # first: tells a later hook failure apart
                reason = _pause_member(model_admin, request, organization, pause)
        except REFUSALS as error:
            reason = str(error.message)
        except Exception:
            logger.exception(
                "admin_member_pause_failed",
                member_id=str(pause.member_pk),
                organization_id=str(organization.pk),
                committed=bool(committed),
            )
            reason = None if committed else "An unexpected error occurred."
        if reason is None:
            model_admin.message_user(request, f"{pause.label} was paused.", messages.SUCCESS)
        else:
            outcome = "This save did not change the status. The other edits were saved."
            model_admin.message_user(request, f"{pause.label} was not paused: {reason} {outcome}", messages.ERROR)

    transaction.on_commit(_pause)


def _pause_member(
    model_admin: admin.ModelAdmin,  # type: ignore[type-arg]
    request: HttpRequest,
    organization: models.Organization,
    pause: DeferredPause,
) -> str | None:
    """Lock the subscriptions, then the member, and pause it. Returns the reason when it does not pause."""
    organization_service.lock_live_subscriptions(pause.user_id, organization.pk)
    member = models.OrganizationMember.objects.select_for_update(of=("self",)).filter(pk=pause.member_pk).first()
    if member is None:
        return "The member was removed meanwhile."
    # The locks above are for this pair only, and the admin chose to pause this pair only.
    if (member.user_id, member.organization_id) != (pause.user_id, organization.pk):
        return "The member was moved meanwhile."
    # A newer status wins: a pause must not lift a ban that came after the page was saved.
    if member.status != pause.stored_status:
        return "The status changed meanwhile."
    organization_service.update_member(member, status=Status.PAUSED, by_platform_admin=True)
    changed = {"name": str(member._meta.verbose_name), "object": str(member), "fields": ["Status"]}
    model_admin.log_change(request, organization, [{"changed": changed}])
    return None


class MemberChangeRefusalMixin:
    """Roll back the whole save when ``update_member`` fails, and show why.

    The form refuses what it can see. This catches the rest, for example a Stripe failure. Put it before
    ``LockStaffRowsMixin``, so that its transaction is the outer one.
    """

    def changeform_view(
        self, request: HttpRequest, object_id: str | None = None, form_url: str = "", extra_context: t.Any = None
    ) -> t.Any:
        """Run a POST in one transaction, and turn a refusal into a message."""
        view = super().changeform_view  # type: ignore[misc]
        if request.method != "POST":
            return view(request, object_id, form_url, extra_context)
        try:
            with transaction.atomic():
                return view(request, object_id, form_url, extra_context)
        except REFUSALS as error:
            # Outside the atomic block: everything is rolled back, also the ``on_commit`` callbacks.
            self.message_user(request, f"Nothing was saved: {error.message}", messages.ERROR)  # type: ignore[attr-defined]
            return HttpResponseRedirect(request.get_full_path())
