"""Read-only admin for day memberships for other people (#2072)."""

from django.contrib import admin
from django.http import HttpRequest
from django.urls import reverse
from django.utils.html import format_html
from unfold.admin import ModelAdmin

from events import models
from events.admin.base import OrganizationLinkMixin
from events.admin.subscription import NoOwnDeleteMixin


@admin.register(models.DayMemberNoticeConfirmation)
class DayMemberNoticeConfirmationAdmin(NoOwnDeleteMixin, ModelAdmin, OrganizationLinkMixin):  # type: ignore[misc]
    """Organizers' confirmations of the notice: evidence, never added, edited or deleted here."""

    list_display = ["__str__", "organization_link", "tier_name", "version", "user_email", "confirmed_at"]
    list_select_related = ["organization"]
    list_filter = ["version"]
    search_fields = ["organization__name", "tier_name", "user_email"]
    date_hierarchy = "confirmed_at"

    def has_add_permission(self, request: HttpRequest) -> bool:
        """Confirmations are written only when a tier is saved."""
        return False

    def has_change_permission(
        self, request: HttpRequest, obj: models.DayMemberNoticeConfirmation | None = None
    ) -> bool:
        """Evidence never changes."""
        return False


@admin.register(models.TicketDayMember)
class TicketDayMemberAdmin(NoOwnDeleteMixin, ModelAdmin):  # type: ignore[misc]
    """The state of tickets for another person.

    ``fields`` is an allowlist. Never add the person's name, email, code or declined hashes: admin pages and the
    admin log must not hold the data of the person.
    """

    fields = ["id", "ticket_link", "state", "erased_reason", "emailed_at", "email_failed_at"]
    readonly_fields = fields
    list_display = fields
    list_filter = ["state", "erased_reason"]
    search_fields = ["=id", "=ticket__id"]

    @admin.display(description="Ticket")
    def ticket_link(self, obj: models.TicketDayMember) -> str:
        url = reverse("admin:events_ticket_change", args=[obj.ticket_id])
        return format_html('<a href="{}">{}</a>', url, obj.ticket_id)

    def has_add_permission(self, request: HttpRequest) -> bool:
        """Rows are written only by the day member service."""
        return False

    def has_change_permission(self, request: HttpRequest, obj: models.TicketDayMember | None = None) -> bool:
        """Changes go through the day member service."""
        return False
