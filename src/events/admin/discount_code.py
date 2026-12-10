# src/events/admin/discount_code.py
"""Admin class for DiscountCode model."""

import typing as t

from django.contrib import admin
from django.http import HttpRequest
from unfold.admin import ModelAdmin
from unfold.contrib.filters.admin import AutocompleteSelectFilter

from events import models
from events.admin.base import EditGuardForm, OrganizationLinkMixin, SaveEditedFieldsMixin
from events.service.discount_code_service import lock_scope_targets


@admin.register(models.DiscountCode)
class DiscountCodeAdmin(SaveEditedFieldsMixin, ModelAdmin, OrganizationLinkMixin):  # type: ignore[misc]
    """Admin for DiscountCode model.

    ``SaveEditedFieldsMixin`` writes only form fields: ``code`` must stay one, because ``clean()`` upper-cases it.
    """

    form = EditGuardForm
    list_display = [
        "code",
        "organization_link",
        "discount_type",
        "discount_display",
        "usage_display",
        "is_active_display",
        "valid_from",
        "valid_until",
    ]
    list_select_related = ["organization"]
    list_filter = ["discount_type", "is_active", ("organization", AutocompleteSelectFilter)]
    list_filter_submit = True
    search_fields = ["code", "organization__name"]
    autocomplete_fields = ["organization"]
    filter_horizontal = ["series", "events", "tiers"]
    readonly_fields = ["times_used", "created_at", "updated_at"]
    date_hierarchy = "created_at"
    fieldsets = [
        (None, {"fields": ["code", "organization", "is_active"]}),
        ("Discount", {"fields": ["discount_type", "discount_value", "currency"]}),
        ("Validity", {"fields": ["valid_from", "valid_until"]}),
        ("Usage Limits", {"fields": ["max_uses", "max_uses_per_user", "times_used", "min_purchase_amount"]}),
        ("Scope (leave empty for org-wide)", {"fields": ["series", "events", "tiers"]}),
        ("Metadata", {"fields": [("created_at", "updated_at")]}),
    ]

    def save_model(self, request: HttpRequest, obj: models.DiscountCode, form: t.Any, change: bool) -> None:
        """Lock the targets of a changed scope first, then write the code row (#1812).

        Same order as ``update_discount_code``: tiers -> series -> events -> code row -> M2M rows (written later by
        ``save_related``). A delete of a target then cannot read the codes before this link commits and leave the
        code org-wide. A change that does not touch the scope takes no lock; a new code always does.
        """
        if not change or {"series", "events", "tiers"} & set(form.changed_data):
            data = form.cleaned_data
            lock_scope_targets(
                obj.organization,
                series_ids=[s.pk for s in data.get("series", ())],
                event_ids=[e.pk for e in data.get("events", ())],
                tier_ids=[x.pk for x in data.get("tiers", ())],
            )
        super().save_model(request, obj, form, change)

    @admin.display(description="Discount")
    def discount_display(self, obj: models.DiscountCode) -> str:
        if obj.discount_type == models.DiscountCode.DiscountType.PERCENTAGE:
            return f"{obj.discount_value}%"
        return f"{obj.discount_value} {obj.currency or ''}"

    @admin.display(description="Usage")
    def usage_display(self, obj: models.DiscountCode) -> str:
        limit = obj.max_uses if obj.max_uses is not None else "\u221e"
        return f"{obj.times_used} / {limit}"

    @admin.display(description="Active", boolean=True)
    def is_active_display(self, obj: models.DiscountCode) -> bool:
        return obj.is_active
