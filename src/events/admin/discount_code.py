# src/events/admin/discount_code.py
"""Admin class for DiscountCode model."""

import typing as t

from django.contrib import admin
from django.forms import BaseInlineFormSet
from django.http import HttpRequest
from unfold.admin import ModelAdmin
from unfold.contrib.filters.admin import AutocompleteSelectFilter

from events import models
from events.admin.base import EditGuardForm, OrganizationLinkMixin, SaveEditedFieldsMixin
from events.service import discount_code_service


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
    readonly_fields = ["scope_required", "times_used", "created_at", "updated_at"]
    date_hierarchy = "created_at"
    fieldsets = [
        (None, {"fields": ["code", "organization", "is_active"]}),
        ("Discount", {"fields": ["discount_type", "discount_value", "currency"]}),
        ("Validity", {"fields": ["valid_from", "valid_until"]}),
        ("Usage Limits", {"fields": ["max_uses", "max_uses_per_user", "times_used", "min_purchase_amount"]}),
        (
            "Scope (empty = org-wide; once a delete empties a scope, the code is valid nowhere until a scope is set)",
            {"fields": ["series", "events", "tiers", "scope_required"]},
        ),
        ("Metadata", {"fields": [("created_at", "updated_at")]}),
    ]

    def save_related(
        self,
        request: HttpRequest,
        form: t.Any,
        formsets: t.Iterable[BaseInlineFormSet[t.Any, t.Any, t.Any]],
        change: bool,
    ) -> None:
        """Set ``scope_required`` from an explicit scope edit (#1812).

        The value comes from the form, not from a re-read of the links (a concurrent delete can cascade them). A
        change counts only when a scope field changed: saving the empty scope of a valid-nowhere code keeps it so.
        """
        super().save_related(request, form, formsets, change)
        scope = ("series", "events", "tiers")
        if not change or set(scope) & set(form.changed_data):
            requested = any(form.cleaned_data[name].exists() for name in scope)
            discount_code_service.set_scope_required(form.instance, requested)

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
