# src/telegram/admin.py

import typing as t

from django.contrib import admin, messages
from django.db import transaction
from django.http import HttpRequest, HttpResponse, HttpResponseRedirect
from django.urls import reverse
from django.utils.html import format_html
from django.utils.safestring import mark_safe
from django.utils.translation import gettext_lazy as _
from unfold.admin import ModelAdmin

from . import models

_ACCOUNT_CLOSING_ATTR = "_telegram_account_closing"


@admin.register(models.TelegramUser)
class TelegramUserAdmin(ModelAdmin):  # type: ignore[misc]
    """Enhanced admin for TelegramUser with status monitoring."""

    list_display = [
        "__str__",
        "user_link",
        "telegram_id",
        "telegram_username",
        "status_display",
        "was_welcomed",
        "created_at",
    ]
    list_filter = ["blocked_by_user", "user_is_deactivated", "was_welcomed", "user__is_active", "created_at"]
    search_fields = [
        "user__username",
        "user__email",
        "telegram_username",
        "user__first_name",
        "user__last_name",
        "telegram_id",
    ]
    readonly_fields = ["telegram_id", "created_at", "updated_at"]
    ordering = ["-created_at"]
    autocomplete_fields = ["user"]
    date_hierarchy = "created_at"

    def save_model(self, request: HttpRequest, obj: models.TelegramUser, form: t.Any, change: bool) -> None:
        """Link the blacklist entries of the handle when an account and a handle are attached.

        Same order as ``connect_accounts``: the account row is locked first (lock order: RevelUser ->
        Organization -> Blacklist), then the row is saved, then the entries are linked. An account that is gone,
        erased or being deleted is refused: nothing is saved.
        """
        user, handle = obj.user, obj.telegram_username
        if not (user and handle and (not change or {"user", "telegram_username"} & set(form.changed_data))):
            super().save_model(request, obj, form, change)
            return

        from events.service.blacklist_service import link_blacklist_entries_by_telegram, lock_open_account

        with transaction.atomic():
            if not lock_open_account(user.pk):
                setattr(request, _ACCOUNT_CLOSING_ATTR, True)
                return
            super().save_model(request, obj, form, change)
            link_blacklist_entries_by_telegram(user, handle)

    def log_addition(self, request: HttpRequest, obj: models.TelegramUser, message: t.Any) -> t.Any:
        """Write no history entry for a save that was refused."""
        if getattr(request, _ACCOUNT_CLOSING_ATTR, False):
            return None
        return super().log_addition(request, obj, message)

    def log_change(self, request: HttpRequest, obj: models.TelegramUser, message: t.Any) -> t.Any:
        """Write no history entry for a save that was refused."""
        if getattr(request, _ACCOUNT_CLOSING_ATTR, False):
            return None
        return super().log_change(request, obj, message)

    def _refused(self, request: HttpRequest) -> HttpResponse | None:
        if not getattr(request, _ACCOUNT_CLOSING_ATTR, False):
            return None
        self.message_user(request, str(_("This account is being deleted.")), messages.ERROR)
        return HttpResponseRedirect(reverse("admin:telegram_telegramuser_changelist"))

    def response_add(
        self, request: HttpRequest, obj: models.TelegramUser, post_url_continue: str | None = None
    ) -> HttpResponse:
        """Go to the changelist with a message when the account is being deleted."""
        return self._refused(request) or t.cast(HttpResponse, super().response_add(request, obj, post_url_continue))

    def response_change(self, request: HttpRequest, obj: models.TelegramUser) -> HttpResponse:
        """Go to the changelist with a message when the account is being deleted."""
        return self._refused(request) or t.cast(HttpResponse, super().response_change(request, obj))

    def user_link(self, obj: models.TelegramUser) -> str:
        if not obj.user:
            return mark_safe('<span style="color: gray;">Not linked</span>')
        url = reverse("admin:accounts_reveluser_change", args=[obj.user.id])
        return format_html('<a href="{}">{}</a>', url, obj.user.username)

    user_link.short_description = "User"  # type: ignore[attr-defined]
    user_link.admin_order_field = "user__username"  # type: ignore[attr-defined]

    @admin.display(description="Status")
    def status_display(self, obj: models.TelegramUser) -> str:
        if obj.blocked_by_user:
            return mark_safe('<span style="color: red;">Blocked by User</span>')
        elif obj.user_is_deactivated:
            return mark_safe('<span style="color: orange;">User Deactivated</span>')
        elif obj.user and not obj.user.is_active:
            return mark_safe('<span style="color: red;">User Inactive</span>')
        else:
            return mark_safe('<span style="color: green;">Active</span>')


@admin.register(models.AccountOTP)
class AccountOTPAdmin(ModelAdmin):  # type: ignore[misc]
    """Read-only admin for telegram account-linking OTPs.

    The raw ``otp`` is a live secret and is never shown; ``used_at``/``expires_at``
    are what support needs to debug a failed linking flow.
    """

    list_display = ["tg_user", "used_display", "expired_display", "used_at", "expires_at", "created_at"]
    list_select_related = ["tg_user", "tg_user__user"]
    list_filter = [("used_at", admin.EmptyFieldListFilter), "expires_at", "created_at"]
    search_fields = ["tg_user__telegram_username", "tg_user__telegram_id", "tg_user__user__email"]
    readonly_fields = ["tg_user", "used_at", "expires_at", "created_at", "updated_at"]
    exclude = ["otp"]
    date_hierarchy = "created_at"
    ordering = ["-created_at"]

    @admin.display(description="Used", boolean=True)
    def used_display(self, obj: models.AccountOTP) -> bool:
        return obj.used_at is not None

    @admin.display(description="Expired", boolean=True)
    def expired_display(self, obj: models.AccountOTP) -> bool:
        return obj.is_expired()

    def has_add_permission(self, request: object) -> bool:
        return False

    def has_change_permission(self, request: object, obj: models.AccountOTP | None = None) -> bool:
        return False
