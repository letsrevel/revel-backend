# src/events/admin/blacklist.py
"""Admin classes for Blacklist and WhitelistRequest models."""

import typing as t

from django.contrib import admin, messages
from django.db import transaction
from django.db.models import Count, QuerySet
from django.http import HttpRequest, HttpResponse, HttpResponseRedirect
from django.urls import reverse
from django.utils.html import format_html
from django.utils.safestring import mark_safe
from django.utils.translation import gettext_lazy as _
from unfold.admin import ModelAdmin
from unfold.contrib.filters.admin import AutocompleteSelectFilter

from events import models
from events.admin.base import (
    CreatedByDefaultMixin,
    EditGuardForm,
    OrganizationLinkMixin,
    SaveEditedFieldsMixin,
    UserLinkMixin,
)

_VANISHED_ATTR = "_blacklist_entry_vanished"
_ACCOUNT_CLOSING_ATTR = "_blacklist_account_closing"


def _flatten(fields: t.Iterable[t.Any]) -> t.Iterator[str]:
    """Flatten the (possibly nested) field names of a fieldset."""
    for field in fields:
        if isinstance(field, (list, tuple)):
            yield from _flatten(field)
        else:
            yield field


@admin.register(models.Blacklist)
class BlacklistAdmin(CreatedByDefaultMixin, ModelAdmin, OrganizationLinkMixin):  # type: ignore[misc]
    """Admin for Blacklist model."""

    list_display = [
        "__str__",
        "organization_link",
        "user_link",
        "email",
        "telegram_username",
        "name_display",
        "created_by_link",
        "created_at",
    ]
    list_select_related = ["organization", "user", "created_by"]
    list_filter = [("organization", AutocompleteSelectFilter), "created_at"]
    list_filter_submit = True
    search_fields = [
        "email",
        "telegram_username",
        "phone_number",
        "first_name",
        "last_name",
        "preferred_name",
        "user__username",
        "user__email",
    ]
    autocomplete_fields = ["organization", "user", "created_by"]
    readonly_fields = ["created_at", "updated_at"]
    date_hierarchy = "created_at"
    fieldsets = [
        (None, {"fields": ["organization", "user", "reason", "created_by"]}),
        ("Hard Identifiers", {"fields": ["email", "telegram_username", "phone_number"]}),
        ("Name Fields (for fuzzy matching)", {"fields": ["first_name", "last_name", "preferred_name"]}),
        ("Metadata", {"fields": [("created_at", "updated_at")]}),
    ]

    def get_readonly_fields(self, request: HttpRequest, obj: models.Blacklist | None = None) -> t.Sequence[str]:
        """On an existing entry only ``reason`` is editable; every identifier, name and link is read-only."""
        if obj is None:
            return self.readonly_fields
        editable = {"reason"}
        fields = [f for _name, options in t.cast(list[t.Any], self.fieldsets) for f in _flatten(options["fields"])]
        return [f for f in fields if f not in editable]

    def save_model(self, request: HttpRequest, obj: models.Blacklist, form: t.Any, change: bool) -> None:
        """Take the organization lock first, like a manual add and the entries kept after an account deletion.

        So an admin save cannot insert an identifier between their check and their write. On a change the row is
        then re-read under lock and only ``reason`` is written, so a concurrent account deletion (which can move
        identifiers, clear names or delete the row) is never overwritten with the values loaded before the lock.
        """
        from events.service.blacklist_service import lock_open_account, lock_organization_for_staff_changes

        # Account row first (lock order: RevelUser -> Organization -> Blacklist). An entry is never linked to an
        # account that is gone, erased or being deleted.
        if not change and obj.user_id and not lock_open_account(obj.user_id):
            setattr(request, _ACCOUNT_CLOSING_ATTR, True)
            return
        lock_organization_for_staff_changes(obj.organization)
        if not change:
            super().save_model(request, obj, form, change)
            return
        locked = models.Blacklist.objects.select_for_update().filter(pk=obj.pk).first()
        if locked is None:
            setattr(request, _VANISHED_ATTR, True)
            return
        locked.reason = obj.reason
        locked.save(update_fields=["reason", "updated_at"])

    def log_addition(self, request: HttpRequest, obj: models.Blacklist, message: t.Any) -> t.Any:
        """Write no history entry for an add that was refused because the account is being deleted."""
        if getattr(request, _ACCOUNT_CLOSING_ATTR, False):
            return None
        return super().log_addition(request, obj, message)

    def response_add(
        self, request: HttpRequest, obj: models.Blacklist, post_url_continue: str | None = None
    ) -> HttpResponse:
        """Tell the admin that the account is being deleted, and go to the changelist."""
        if getattr(request, _ACCOUNT_CLOSING_ATTR, False):
            self.message_user(request, str(_("This account is being deleted.")), messages.ERROR)
            return HttpResponseRedirect(reverse("admin:events_blacklist_changelist"))
        return t.cast(HttpResponse, super().response_add(request, obj, post_url_continue))

    def log_change(self, request: HttpRequest, obj: models.Blacklist, message: t.Any) -> t.Any:
        """Write no history entry for a change that found the entry gone."""
        if getattr(request, _VANISHED_ATTR, False):
            return None
        return super().log_change(request, obj, message)

    def response_change(self, request: HttpRequest, obj: models.Blacklist) -> HttpResponse:
        """Tell the admin that the entry is gone, and go to the changelist (an ``Http404`` text is hidden)."""
        if getattr(request, _VANISHED_ATTR, False):
            self.message_user(request, str(_("This blacklist entry no longer exists.")), messages.ERROR)
            return HttpResponseRedirect(reverse("admin:events_blacklist_changelist"))
        return t.cast(HttpResponse, super().response_change(request, obj))

    def delete_model(self, request: HttpRequest, obj: models.Blacklist) -> None:
        """Lock the organization, then delete. An entry that is already gone is not an error.

        After the commit, the waiting applications of the users the entry matched are advanced, like a removal
        through the service, so staff get their request notice.
        """
        from events.service.blacklist_service import (
            advance_matched_applications_on_commit,
            lock_organization_for_staff_changes,
        )

        lock_organization_for_staff_changes(obj.organization)
        # Re-read under the lock: a rename that committed after the admin loaded ``obj`` must be matched, not the
        # names from before it.
        locked = models.Blacklist.objects.select_for_update().filter(pk=obj.pk).first()
        if locked is None:
            return
        advance_matched_applications_on_commit(locked.organization, [locked])
        locked.delete()

    def delete_queryset(self, request: HttpRequest, queryset: QuerySet[models.Blacklist]) -> None:
        """Lock the organizations of the entries in pk order, then delete.

        After the commit, the waiting membership applications of the users the entries matched are advanced.
        """
        from events.service.blacklist_service import (
            advance_matched_applications_on_commit,
            lock_organization_for_staff_changes,
        )

        # The locks need a transaction of their own: the admin action is not atomic by itself.
        with transaction.atomic():
            organizations = list(
                models.Organization.objects.filter(pk__in=queryset.values_list("organization_id", flat=True)).order_by(
                    "pk"
                )
            )
            for organization in organizations:
                lock_organization_for_staff_changes(organization)
            for organization in organizations:
                entries = list(queryset.filter(organization=organization))
                advance_matched_applications_on_commit(organization, entries)
            queryset.delete()

    @admin.display(description="User")
    def user_link(self, obj: models.Blacklist) -> str | None:
        if not obj.user:
            return "—"
        url = reverse("admin:accounts_reveluser_change", args=[obj.user.id])
        return format_html('<a href="{}">{}</a>', url, obj.user.username)

    @admin.display(description="Created By")
    def created_by_link(self, obj: models.Blacklist) -> str | None:
        if not obj.created_by:
            return "—"
        url = reverse("admin:accounts_reveluser_change", args=[obj.created_by.id])
        return format_html('<a href="{}">{}</a>', url, obj.created_by.username)

    @admin.display(description="Name")
    def name_display(self, obj: models.Blacklist) -> str:
        parts = filter(None, [obj.first_name, obj.last_name])
        name = " ".join(parts)
        if obj.preferred_name:
            name = f"{name} ({obj.preferred_name})" if name else obj.preferred_name
        return name or "—"


@admin.register(models.WhitelistRequest)
class WhitelistRequestAdmin(SaveEditedFieldsMixin, ModelAdmin, UserLinkMixin, OrganizationLinkMixin):  # type: ignore[misc]
    """Admin for WhitelistRequest model."""

    form = EditGuardForm

    list_display = [
        "__str__",
        "user_link",
        "organization_link",
        "status_display",
        "matched_count",
        "decided_by_link",
        "created_at",
    ]
    list_select_related = ["user", "organization", "decided_by"]
    list_filter = ["status", ("organization", AutocompleteSelectFilter), "created_at"]
    list_filter_submit = True
    search_fields = ["user__username", "user__email", "organization__name", "message"]
    autocomplete_fields = ["organization", "user", "decided_by"]
    readonly_fields = ["created_at", "updated_at", "decided_at"]
    filter_horizontal = ["matched_blacklist_entries"]
    date_hierarchy = "created_at"
    fieldsets = [
        (None, {"fields": ["organization", "user", "message"]}),
        ("Status", {"fields": ["status", "decided_by", "decided_at"]}),
        ("Matched Entries", {"fields": ["matched_blacklist_entries"]}),
        ("Metadata", {"fields": [("created_at", "updated_at")]}),
    ]

    def save_model(self, request: HttpRequest, obj: models.WhitelistRequest, form: t.Any, change: bool) -> None:
        """Save, then advance the user's waiting applications (#1855).

        Any save may free an application that waited on this request: a status edit, an add that is already
        approved, or a new user or organization. Staff then get the request notice at once. The advance is
        idempotent (``staff_notified_at``), so it runs on every save.
        """
        from events.service.whitelist_service import advance_applications_on_commit

        super().save_model(request, obj, form, change)
        advance_applications_on_commit(obj.user, obj.organization)

    @admin.display(description="Status")
    def status_display(self, obj: models.WhitelistRequest) -> str:
        colors: dict[t.Any, str] = {
            models.WhitelistRequest.Status.PENDING: "orange",
            models.WhitelistRequest.Status.APPROVED: "green",
            models.WhitelistRequest.Status.REJECTED: "red",
        }
        color = colors.get(obj.status, "gray")
        return mark_safe(f'<span style="color: {color};">{obj.get_status_display()}</span>')

    def get_queryset(self, request: t.Any) -> t.Any:
        return super().get_queryset(request).annotate(_matched_count=Count("matched_blacklist_entries"))

    @admin.display(description="Matched", ordering="_matched_count")
    def matched_count(self, obj: models.WhitelistRequest) -> int:
        return t.cast(int, getattr(obj, "_matched_count", 0))

    @admin.display(description="Decided By")
    def decided_by_link(self, obj: models.WhitelistRequest) -> str | None:
        if not obj.decided_by:
            return "—"
        url = reverse("admin:accounts_reveluser_change", args=[obj.decided_by.id])
        return format_html('<a href="{}">{}</a>', url, obj.decided_by.username)
