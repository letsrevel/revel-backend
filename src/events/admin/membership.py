# src/events/admin/membership.py
"""Admin classes for the tiers, staff, members and membership requests of an organization."""

import typing as t

from django.contrib import admin, messages
from django.contrib.admin.actions import delete_selected
from django.contrib.admin.utils import model_ngettext
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Count, QuerySet
from django.http import HttpRequest, HttpResponse, HttpResponseRedirect
from django.urls import reverse
from django.utils.html import format_html
from django.utils.safestring import mark_safe
from unfold.admin import ModelAdmin
from unfold.contrib.filters.admin import AutocompleteSelectFilter

from events import models
from events.admin import member_status
from events.admin.base import (
    EditGuardForm,
    LockStaffRowsMixin,
    OrganizationLinkMixin,
    SaveEditedFieldsMixin,
    UserLinkMixin,
)
from events.admin.member_rows import OrganizationMemberForm
from events.exceptions import MembershipTierInUseError
from events.service.blacklist_service import lock_organization_for_staff_changes
from events.service.organization_service import membership_tier_delete as membership_service
from events.utils.membership_access import is_banned_status


@admin.register(models.MembershipTier)
class MembershipTierAdmin(SaveEditedFieldsMixin, ModelAdmin, OrganizationLinkMixin):  # type: ignore[misc]
    """Admin for MembershipTier model."""

    form = EditGuardForm

    list_display = ["__str__", "name", "kind", "organization_link", "member_count", "created_at"]
    list_select_related = ["organization"]
    list_filter = [("organization", AutocompleteSelectFilter), "kind", "created_at"]
    list_filter_submit = True
    search_fields = ["name", "organization__name"]
    autocomplete_fields = ["organization"]
    readonly_fields = ["created_at", "updated_at"]
    date_hierarchy = "created_at"

    def get_readonly_fields(self, request: HttpRequest, obj: models.MembershipTier | None = None) -> list[str]:
        """``kind`` and ``organization`` are immutable once the tier exists.

        Moving a tier would strand the tokens and members that reference it (#1745).
        """
        fields: list[str] = list(super().get_readonly_fields(request, obj))
        return [*fields, "kind", "organization"] if obj else fields

    def get_queryset(self, request: HttpRequest) -> QuerySet[models.MembershipTier]:
        qs: QuerySet[models.MembershipTier] = super().get_queryset(request)
        return qs.annotate(_member_count=Count("members"))

    @admin.display(description="Members", ordering="_member_count")
    def member_count(self, obj: models.MembershipTier) -> int:
        return t.cast(int, getattr(obj, "_member_count", 0))

    def get_deleted_objects(
        self, objs: t.Sequence[models.MembershipTier] | QuerySet[models.MembershipTier], request: HttpRequest
    ) -> tuple[list[t.Any], dict[str, int], set[str], list[str]]:
        """List a tier that the service refuses as protected: the delete page and the bulk action refuse it (#1840)."""
        deleted, counts, perms_needed, protected = super().get_deleted_objects(objs, request)
        refused = membership_service.refused_membership_tiers(list(objs))
        return deleted, counts, perms_needed, [*protected, *(f"{tier}: {message}" for tier, message in refused.items())]

    # Deleting a tier SET_NULLs members with a signal-less bulk UPDATE, so the register must be
    # re-pointed by the service; the stock admin delete would bypass it (#1318).
    def delete_model(self, request: HttpRequest, obj: models.MembershipTier) -> None:
        # The log entry is written in the savepoint of the delete, so a refused tier has none (#1840).
        with transaction.atomic():
            super().log_deletions(request, [obj])
            if not self._delete_tier(request, obj, nowait=False):
                transaction.set_rollback(True)
                request._membership_tier_delete_refused = True  # type: ignore[attr-defined]

    def log_deletions(self, request: HttpRequest, queryset: t.Any) -> list[t.Any]:
        """Do not log before the delete: ``delete_model`` and ``delete_tiers`` log each deleted tier (#1840)."""
        return []

    def response_delete(self, request: HttpRequest, obj_display: str, obj_id: t.Any) -> HttpResponse:
        """After a refused delete, go back to the tier without Django's "deleted successfully" message."""
        if getattr(request, "_membership_tier_delete_refused", False):
            return HttpResponseRedirect(reverse("admin:events_membershiptier_change", args=[obj_id]))
        return t.cast(HttpResponse, super().response_delete(request, obj_display, obj_id))

    def _delete_tier(self, request: HttpRequest, obj: models.MembershipTier, *, nowait: bool) -> bool:
        """Delete one tier through the service and tell what it paused or narrowed. False when it was refused."""
        try:
            result = membership_service.delete_membership_tier(obj, nowait=nowait)
        except MembershipTierInUseError as exc:
            self.message_user(request, str(exc), messages.ERROR)
            return False
        if result.paused_ticket_tiers:
            # The ticket tiers that were restricted only to this tier are paused, not opened to everyone (#1823).
            names = ", ".join(f"{tier.event.name}: {tier.name}" for tier in result.paused_ticket_tiers)
            self.message_user(
                request, f"Sales paused for ticket tiers restricted only to {obj.name}: {names}", messages.WARNING
            )
        if result.narrowed:
            # Polls limited only to this tier are staff-only now, not open to every member (#1838).
            names = ", ".join(f"{row.name} ({row.detail})" for row in result.narrowed)
            self.message_user(
                request, f"Polls limited only to {obj.name} are staff-only now: {names}", messages.WARNING
            )
        return True

    def delete_tiers(self, request: HttpRequest, queryset: QuerySet[models.MembershipTier]) -> int:
        """Delete the selection in one transaction; log each tier only when it is deleted. Returns the count.

        All deletes run in one transaction: the rows of the whole selection are locked first (#1823). Each run then
        holds the earlier tier rows, so it never waits for a lock (#1841) and a busy row refuses that tier. The log
        entry is written in the same savepoint as the delete, so a refused tier has none (#1840).
        """
        membership_service.lock_membership_tiers_for_bulk_delete(queryset)
        deleted = 0
        for tier in list(queryset):
            with transaction.atomic():
                super().log_deletions(request, [tier])
                if not self._delete_tier(request, tier, nowait=True):
                    transaction.set_rollback(True)  # drops the log entry with the refused delete
                    continue
            deleted += 1
        return deleted

    def delete_queryset(self, request: HttpRequest, queryset: QuerySet[models.MembershipTier]) -> None:
        self.delete_tiers(request, queryset)

    def get_actions(self, request: HttpRequest) -> dict[str, t.Any]:
        """Replace the stock bulk delete: it logs and counts the whole selection, also the tiers the service refuses."""
        actions: dict[str, t.Any] = super().get_actions(request)
        if "delete_selected" in actions:
            _func, name, description = actions["delete_selected"]
            actions["delete_selected"] = (_delete_selected_tiers, name, description)
        return actions


def _delete_selected_tiers(
    modeladmin: MembershipTierAdmin, request: HttpRequest, queryset: QuerySet[models.MembershipTier]
) -> HttpResponse | None:
    """Django's ``delete_selected``, except that the confirmed delete logs and counts only the deleted tiers (#1840).

    The confirmation page, the protected list (``get_deleted_objects``) and the permission check stay Django's.
    """
    if not request.POST.get("post"):
        return t.cast(HttpResponse | None, delete_selected(modeladmin, request, queryset))
    _objects, _counts, perms_needed, protected = modeladmin.get_deleted_objects(queryset, request)
    if perms_needed or protected:
        return t.cast(HttpResponse | None, delete_selected(modeladmin, request, queryset))
    deleted = modeladmin.delete_tiers(request, queryset)
    if deleted:
        modeladmin.message_user(
            request,
            f"Successfully deleted {deleted} {model_ngettext(modeladmin.opts, deleted)}.",
            messages.SUCCESS,
        )
    return None


@admin.register(models.OrganizationStaff)
class OrganizationStaffAdmin(LockStaffRowsMixin, ModelAdmin, UserLinkMixin, OrganizationLinkMixin):  # type: ignore[misc]
    """Admin for OrganizationStaff model."""

    form = EditGuardForm

    list_display = ["__str__", "user_link", "organization_link", "permissions_summary", "created_at"]
    list_select_related = ["user", "organization"]
    list_filter = [("organization", AutocompleteSelectFilter), "created_at"]
    list_filter_submit = True
    search_fields = ["user__username", "user__email", "organization__name"]
    autocomplete_fields = ["user", "organization"]
    readonly_fields = ["created_at", "updated_at"]
    date_hierarchy = "created_at"

    @admin.display(description="Permissions")
    def permissions_summary(self, obj: models.OrganizationStaff) -> str:
        if not obj.permissions:
            return "None"
        default_perms = obj.permissions.get("default", {})
        active_perms = [k for k, v in default_perms.items() if v]
        return ", ".join(active_perms) if active_perms else "None"


@admin.register(models.OrganizationMember)
class OrganizationMemberAdmin(member_status.MemberChangeRefusalMixin, ModelAdmin, UserLinkMixin, OrganizationLinkMixin):  # type: ignore[misc]
    """Admin for OrganizationMember model."""

    form = OrganizationMemberForm

    list_display = ["__str__", "user_link", "organization_link", "status", "tier_name", "created_at"]
    list_select_related = ["user", "organization", "tier"]
    list_filter = [
        "status",
        ("organization", AutocompleteSelectFilter),
        ("tier", AutocompleteSelectFilter),
        "created_at",
    ]
    list_filter_submit = True
    search_fields = ["user__username", "user__email", "organization__name"]
    autocomplete_fields = ["user", "organization", "tier"]
    readonly_fields = ["created_at", "updated_at"]
    date_hierarchy = "created_at"

    def get_fieldsets(self, request: HttpRequest, obj: models.OrganizationMember | None = None) -> list[t.Any]:
        """Keep the hidden ``shown`` value out of sight: Unfold draws a label row for a hidden input too."""
        fields = [name for name in self.get_fields(request, obj) if name != "shown"]
        return [(None, {"fields": fields}), (None, {"fields": ["shown"], "classes": ["hidden"]})]

    def save_model(self, request: HttpRequest, obj: models.OrganizationMember, form: t.Any, change: bool) -> None:
        """Change a member as the API does (#2151). A new member is a plain insert.

        A new banned member locks the organization first: the ban removes the staff role.
        """
        if change:
            member_status.save_member_edit(form)
            return
        if is_banned_status(obj.status):
            lock_organization_for_staff_changes(obj.organization)
        super().save_model(request, obj, form, change)

    def delete_model(self, request: HttpRequest, obj: models.OrganizationMember) -> None:
        """Remove the member as the API does (#2152)."""
        self._remove([obj])

    def delete_queryset(self, request: HttpRequest, queryset: QuerySet[models.OrganizationMember]) -> None:
        """Remove the selected members as the API does (#2152)."""
        self._remove(queryset)

    def _remove(self, members: t.Iterable[models.OrganizationMember]) -> None:
        try:
            member_status.remove_members({m.pk: (m.user_id, m.organization_id) for m in members})
        except member_status.MemberMovedError as error:
            # An exception, so that the log entry of the delete is rolled back too.
            raise PermissionDenied(error.message) from error

    @admin.display(description="Tier")
    def tier_name(self, obj: models.OrganizationMember) -> str:
        return obj.tier.name if obj.tier else "—"


@admin.register(models.OrganizationMembershipRequest)
class OrganizationMembershipRequestAdmin(SaveEditedFieldsMixin, ModelAdmin, UserLinkMixin, OrganizationLinkMixin):  # type: ignore[misc]
    """Admin for OrganizationMembershipRequest model."""

    form = EditGuardForm

    list_display = ["__str__", "user_link", "organization_link", "status_display", "decided_by_link", "created_at"]
    list_select_related = ["user", "organization", "decided_by"]
    list_filter = ["status", ("organization", AutocompleteSelectFilter), "created_at"]
    list_filter_submit = True
    search_fields = ["user__username", "user__email", "organization__name", "message"]
    autocomplete_fields = ["user", "organization", "decided_by"]
    readonly_fields = ["created_at", "updated_at"]
    date_hierarchy = "created_at"

    @admin.display(description="Status")
    def status_display(self, obj: models.OrganizationMembershipRequest) -> str:
        colors: dict[t.Any, str] = {
            models.OrganizationMembershipRequest.Status.PENDING: "orange",
            models.OrganizationMembershipRequest.Status.APPROVED: "green",
            models.OrganizationMembershipRequest.Status.REJECTED: "red",
        }
        color = colors.get(obj.status, "gray")
        return mark_safe(f'<span style="color: {color};">{obj.get_status_display()}</span>')

    @admin.display(description="Decided By")
    def decided_by_link(self, obj: models.OrganizationMembershipRequest) -> str | None:
        if not obj.decided_by:
            return "—"
        url = reverse("admin:accounts_reveluser_change", args=[obj.decided_by.id])
        return format_html('<a href="{}">{}</a>', url, obj.decided_by.username)
