"""Read-only admin for checkbox answers (#2071)."""

from django.contrib import admin
from django.http import HttpRequest
from unfold.admin import ModelAdmin

from events import models
from events.admin.base import UserLinkMixin
from events.admin.subscription import NoOwnDeleteMixin


@admin.register(models.CheckboxAcceptance)
class CheckboxAcceptanceAdmin(NoOwnDeleteMixin, ModelAdmin, UserLinkMixin):  # type: ignore[misc]
    """The buyers' answers: evidence, never added, edited or deleted here (cascades still delete them)."""

    list_display = ["__str__", "user_link", "event", "answered_at"]
    list_select_related = ["user", "event__organization"]
    search_fields = ["user__username", "user__email", "event__name"]
    date_hierarchy = "answered_at"

    def has_add_permission(self, request: HttpRequest) -> bool:
        """Answers are written only by checkout and RSVP."""
        return False

    def has_change_permission(self, request: HttpRequest, obj: models.CheckboxAcceptance | None = None) -> bool:
        """Answers never change."""
        return False
