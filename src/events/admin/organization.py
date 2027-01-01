# src/events/admin/organization.py
"""Admin classes for Organization and related models."""

import typing as t
import uuid
from datetime import datetime

from django import forms
from django.conf import settings
from django.contrib import admin, messages
from django.contrib.admin.actions import delete_selected
from django.contrib.admin.utils import model_ngettext
from django.core.exceptions import NON_FIELD_ERRORS, PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Count, Exists, OuterRef, QuerySet, Subquery
from django.db.models.functions import Coalesce
from django.http import HttpRequest, HttpResponse, HttpResponseRedirect
from django.urls import reverse
from django.utils.html import format_html
from django.utils.safestring import mark_safe
from django.utils.translation import gettext_lazy as _
from django.utils.translation import ngettext
from unfold.admin import ModelAdmin
from unfold.contrib.filters.admin import AutocompleteSelectFilter
from unfold.decorators import action

from accounts.models import RevelUser
from common.models import STRIPE_CONNECTED_Q
from common.service.stripe_connect_service import apply_stripe_status
from events import models
from events.admin import member_status
from events.admin.base import (
    EditGuardForm,
    EventSeriesInline,
    InclusiveRangeDateFilter,
    LockStaffRowsMixin,
    MembershipTierInline,
    OrganizationLinkMixin,
    OrganizationMemberForm,
    OrganizationMemberFormSet,
    OrganizationMemberInline,
    OrganizationQuestionnaireInline,
    OrganizationStaffInline,
    SaveEditedFieldsMixin,
    UserLinkMixin,
    VenueInline,
    format_city,
    frontend_url,
    view_on_revel_link,
)
from events.admin.ownership_transfer import transfer_ownership_view
from events.exceptions import EventHasTicketsError, MembershipTierInUseError, OrgVisibilityBelowLiveEventsError
from events.service import custom_domain_service, organization_service, pending_checkout, turnstile_hostname_service
from events.service.org_visibility import check_org_lowering
from events.service.organization_service import contact as contact_service
from events.service.organization_service import membership_tier_delete as membership_service
from events.service.organization_service.tokens import GRANT_INVARIANT_MESSAGE
from events.service.sold_ticket_guard import ORGANIZATION_HAS_TICKETS_MESSAGE, sold_tickets
from events.service.tenant_service import invalidate_tenant_cache


class StripeConnectedFilter(admin.SimpleListFilter):
    """Filter organizations by whether Stripe Connect onboarding is complete."""

    title = "Stripe connected"
    parameter_name = "stripe_connected"

    def lookups(self, request: HttpRequest, model_admin: admin.ModelAdmin) -> list[tuple[str, str]]:  # type: ignore[type-arg]
        return [("yes", "Yes"), ("no", "No")]

    def queryset(self, request: HttpRequest, queryset: QuerySet[models.Organization]) -> QuerySet[models.Organization]:
        if self.value() == "yes":
            return queryset.filter(STRIPE_CONNECTED_Q)
        if self.value() == "no":
            return queryset.exclude(STRIPE_CONNECTED_Q)
        return queryset


class HasEventsFilter(admin.SimpleListFilter):
    """Filter organizations by whether they have at least one non-template event."""

    title = "has events"
    parameter_name = "has_events"

    def lookups(self, request: HttpRequest, model_admin: admin.ModelAdmin) -> list[tuple[str, str]]:  # type: ignore[type-arg]
        return [("yes", "Yes"), ("no", "No")]

    def queryset(self, request: HttpRequest, queryset: QuerySet[models.Organization]) -> QuerySet[models.Organization]:
        has_events = Exists(models.Event.objects.exclude_templates().filter(organization=OuterRef("pk")))
        if self.value() == "yes":
            return queryset.filter(has_events)
        if self.value() == "no":
            return queryset.filter(~has_events)
        return queryset


class VatStatusFilter(admin.SimpleListFilter):
    """Filter organizations by VAT ID presence and VIES validation state."""

    title = "VAT status"
    parameter_name = "vat_status"

    def lookups(self, request: HttpRequest, model_admin: admin.ModelAdmin) -> list[tuple[str, str]]:  # type: ignore[type-arg]
        return [
            ("none", "No VAT ID"),
            ("unvalidated", "VAT ID, not validated"),
            ("validated", "VAT ID validated"),
        ]

    def queryset(self, request: HttpRequest, queryset: QuerySet[models.Organization]) -> QuerySet[models.Organization]:
        if self.value() == "none":
            return queryset.filter(vat_id="")
        if self.value() == "unvalidated":
            return queryset.exclude(vat_id="").filter(vat_id_validated=False)
        if self.value() == "validated":
            return queryset.exclude(vat_id="").filter(vat_id_validated=True)
        return queryset


class AcquisitionSourceFilter(admin.SimpleListFilter):
    """Filter organizations by the ``utm_source`` they were created through (#1075)."""

    title = "acquisition source"
    parameter_name = "utm_source"

    def lookups(self, request: HttpRequest, model_admin: admin.ModelAdmin) -> list[tuple[str, str]]:  # type: ignore[type-arg]
        sources = (
            models.Organization.objects.filter(attribution__utm_source__isnull=False)
            .values_list("attribution__utm_source", flat=True)
            .distinct()
            .order_by("attribution__utm_source")
        )
        return [("__direct__", "Direct (no source)"), *((s, s) for s in sources)]

    def queryset(self, request: HttpRequest, queryset: QuerySet[models.Organization]) -> QuerySet[models.Organization]:
        if self.value() == "__direct__":
            return queryset.filter(attribution__utm_source__isnull=True)
        if self.value():
            return queryset.filter(attribution__utm_source=self.value())
        return queryset


class OrganizationAdminForm(forms.ModelForm):  # type: ignore[type-arg]
    """Resets contact verification state before model validation runs."""

    def clean(self) -> dict[str, t.Any] | None:
        """Un-verify a changed contact email, unless the superuser set the flag in the same save.

        ``Organization.clean()`` (run by ``_post_clean``) rejects a contact method without a verified
        email, and ``contact_method`` is not a form field, so the reset has to happen here, ahead of it.
        The service path (``update_contact_email``) resets it the same way.
        """
        cleaned = super().clean()
        if "contact_email" in self.changed_data and "contact_email_verified" not in self.changed_data:
            self.instance.contact_email_verified = False
            self.instance.contact_method = models.Organization.ContactMethod.NONE
            if cleaned is not None and "contact_email_verified" in cleaned:
                cleaned["contact_email_verified"] = False  # construct_instance would restore the old value
        visibility = (cleaned or {}).get("visibility")
        if not self.instance._state.adding and visibility and "visibility" in self.changed_data:
            # Same rule as the API (#1882). The admin view's transaction keeps the org lock until the save.
            try:
                check_org_lowering(self.instance, visibility)
            except OrgVisibilityBelowLiveEventsError as error:
                message = ngettext(
                    "{count} live event needs at least {required}. Unpublish it or wait until it ends.",
                    "{count} live events need at least {required}. Unpublish them or wait until they end.",
                    error.blocking_events,
                )
                self.add_error("visibility", message.format(count=error.blocking_events, required=error.required_min))
        return cleaned


@admin.register(models.Organization)
class OrganizationAdmin(member_status.MemberChangeRefusalMixin, LockStaffRowsMixin, ModelAdmin, UserLinkMixin):  # type: ignore[misc]
    """Admin model for Organizations."""

    form = OrganizationAdminForm

    SUPERUSER_ONLY_FIELDS: t.ClassVar[tuple[str, ...]] = (
        "vat_id_validated",
        "vat_id_validated_at",
        "platform_fee_percent",
        "platform_fee_fixed",
        "contact_email_verified",
        "custom_domain_enabled",  # platform switch for white-label domains
    )

    def get_readonly_fields(
        self, request: HttpRequest, obj: models.Organization | None = None
    ) -> tuple[str, ...] | list[str]:
        readonly = tuple(super().get_readonly_fields(request, obj))
        if not request.user.is_superuser:
            readonly = readonly + self.SUPERUSER_ONLY_FIELDS
        if obj is not None:
            # Nobody edits the owner here, superusers included: the "Transfer ownership" action is the only way
            # (#1668). It stays settable on the add form.
            readonly = readonly + ("owner",)
        return readonly

    def has_transfer_ownership_permission(self, request: HttpRequest, object_id: t.Any = None) -> bool:
        """Only superusers move an organization to a new owner."""
        return bool(request.user.is_superuser)

    @action(  # type: ignore[untyped-decorator]
        description=_("Transfer ownership"), permissions=["transfer_ownership"], icon="swap_horiz"
    )
    def transfer_ownership(self, request: HttpRequest, object_id: t.Any) -> HttpResponse:
        """Open the admin ownership transfer form for this organization."""
        return transfer_ownership_view(self, request, object_id)

    def get_deleted_objects(
        self, objs: t.Sequence[models.Organization] | QuerySet[models.Organization], request: HttpRequest
    ) -> tuple[list[t.Any], dict[str, int], set[str], list[str]]:
        """List an organization with an event that has sold tickets as protected (#1797)."""
        deleted, counts, perms_needed, protected = super().get_deleted_objects(objs, request)
        sold = sold_tickets(models.Ticket.objects.filter(event__organization__in=[o.pk for o in objs]))
        blocked = models.Organization.objects.filter(pk__in=sold.values("event__organization_id"))
        return (
            deleted,
            counts,
            perms_needed,
            [*protected, *(f"{o}: {ORGANIZATION_HAS_TICKETS_MESSAGE}" for o in blocked)],
        )

    def delete_model(self, request: HttpRequest, obj: models.Organization) -> None:
        # get_deleted_objects refuses an organization with sold tickets first; this catches a late one (#1797).
        try:
            organization_service.delete_organization(obj)
        except EventHasTicketsError as exc:
            raise PermissionDenied(str(exc)) from exc

    def delete_queryset(self, request: HttpRequest, queryset: QuerySet[models.Organization]) -> None:
        # As for events and series: lock the rows of the whole selection in the global order, then one delete()
        # per row. A queryset delete skips the image-file cleanup (#1549). Each delete_model ends its own checkouts.
        pending_checkout.lock_for_bulk_delete(
            models.Ticket.objects.filter(event__organization__in=queryset),
            tiers=models.TicketTier.objects.filter(event__organization__in=queryset),
            parents=[
                queryset,
                models.EventSeries.objects.filter(organization__in=queryset),
                models.Event.objects.filter(organization__in=queryset),
            ],
            passes=models.SeriesPass.objects.filter(event_series__organization__in=queryset),
        )
        for organization in queryset:
            self.delete_model(request, organization)

    def save_model(self, request: HttpRequest, obj: models.Organization, form: t.Any, change: bool) -> None:
        """Drop the tenant-cache entry when the custom-domain kill switch flips.

        Flipping ``custom_domain_enabled`` changes whether the active hostname resolves, so the cached
        answer for it must go. Invalidation waits for commit, so a rolled-back save leaves the cache alone.
        Switching it back on also signs out the sessions issued before it was switched off.
        """
        # A changed VAT ID is no longer the one that was validated; reset the derived state as the
        # service path does. The contact-email reset happens earlier, in OrganizationAdminForm.clean().
        if "vat_id" in form.changed_data:
            obj.vat_id_validated_at = None
            obj.vies_request_identifier = ""
            if "vat_id_validated" not in form.changed_data:
                obj.vat_id_validated = False
            if obj.vat_id:
                # Same derivation as common.service.vies_service.set_vat_id. That setter (via
                # set_org_vat_id) is not called here: it does synchronous VIES I/O and raises HttpError.
                obj.vat_country_code = obj.vat_id[:2].upper()
        if change:
            # save() writes every column. An ownership transfer can commit between this request's read and its
            # write: keep the stored owner and referral (read-only here), under the row lock (#1668).
            obj.owner_id, obj.referral_id, stored_visibility = (
                models.Organization.objects.select_for_update()
                .values_list("owner_id", "referral_id", "visibility")
                .get(pk=obj.pk)
            )
            if "visibility" not in form.changed_data:
                # A publish can raise the visibility meanwhile (#1882): keep it, do not write the stale value back.
                obj.visibility = stored_visibility
        super().save_model(request, obj, form, change)
        if (
            obj.contact_email
            and "contact_email" in form.changed_data
            and "contact_email_verified" not in form.changed_data
        ):
            contact_service.create_and_send_contact_email_verification(
                obj, obj.contact_email, t.cast(RevelUser, request.user)
            )
        flipped = "custom_domain_enabled" in form.changed_data
        if flipped and obj.custom_domain_enabled:
            custom_domain_service.restart_domain_sessions(obj)
        if flipped and obj.custom_domain:
            hostname = obj.custom_domain
            transaction.on_commit(lambda: invalidate_tenant_cache(hostname))
            turnstile_hostname_service.schedule_reconcile()  # the switch adds or removes the hostname on the widget

    def save_formset(self, request: HttpRequest, form: t.Any, formset: t.Any, change: bool) -> None:
        """Pause members after the commit: a pause calls Stripe, and this transaction holds the org lock (#2151)."""
        super().save_formset(request, form, formset, change)
        if isinstance(formset, OrganizationMemberFormSet):
            for pause in getattr(formset, "pauses", []):
                member_status.pause_on_commit(self, request, form.instance, pause)

    list_display = [
        "name",
        "slug",
        "city_display",
        "open_on_revel",
        "owner_link",
        "members_count",
        "events_count",
        "last_event_created",
        "payments_count",
        "stripe_connected",
        "vat_status",
        "visibility",
        "acquisition_source",
        "created_at",
    ]
    list_filter = [
        StripeConnectedFilter,
        HasEventsFilter,
        VatStatusFilter,
        AcquisitionSourceFilter,
        "visibility",
        ("created_at", InclusiveRangeDateFilter),
    ]
    list_filter_submit = True
    list_select_related = ["owner", "city"]
    ordering = ["-created_at"]
    search_fields = ["name", "slug", "owner__username"]
    autocomplete_fields = ["owner", "city", "staff_members", "members"]
    prepopulated_fields = {"slug": ("name",)}
    readonly_fields = ["id", "view_on_revel", "attribution", "custom_domain", "referral"]
    actions_detail = ["transfer_ownership"]
    actions = ["bind_platform_stripe_account", "unbind_platform_stripe_account", "clear_stripe_connect_account"]

    tabs = [
        ("Settings", ["Settings", "Social", "Custom domain"]),
        ("Billing", ["Billing"]),
        ("People", ["Staff", "Members", "Tiers"]),
        ("Content", ["Series", "Questionnaires", "Venues"]),
    ]

    fieldsets = [
        (
            "Settings",
            {
                "fields": [
                    "id",
                    "view_on_revel",
                    "name",
                    "slug",
                    "owner",
                    "referral",
                    "description",
                    "city",
                    "visibility",
                    "accept_membership_requests",
                    "requires_full_profile",
                    "contact_email",
                    "contact_email_verified",
                    "attribution",
                ],
            },
        ),
        (
            "Social",
            {
                "fields": [
                    "instagram_url",
                    "facebook_url",
                    "bluesky_url",
                    "telegram_url",
                ],
            },
        ),
        (
            "Custom domain",
            {"fields": ["custom_domain_enabled", "custom_domain"]},
        ),
        (
            "Billing",
            {
                "fields": [
                    "billing_name",
                    "vat_id",
                    "vat_country_code",
                    "vat_rate",
                    "vat_id_validated",
                    "vat_id_validated_at",
                    "tax_registration_number",
                    "small_business_scheme",
                    "billing_address",
                    "billing_address_line1",
                    "billing_address_line2",
                    "billing_postal_code",
                    "billing_city",
                    "billing_subdivision",
                    "billing_country_code",
                    "billing_email",
                    "platform_fee_percent",
                    "platform_fee_fixed",
                ],
            },
        ),
    ]

    inlines = [
        OrganizationStaffInline,
        OrganizationMemberInline,
        MembershipTierInline,
        EventSeriesInline,
        OrganizationQuestionnaireInline,
        VenueInline,
    ]

    @admin.action(description="Bind to platform Stripe account (superuser only)")
    def bind_platform_stripe_account(self, request: HttpRequest, queryset: QuerySet[models.Organization]) -> None:
        """Point ONE org at the platform's own Stripe account.

        Connect onboarding always creates a NEW account, so the host operator
        binds the platform account explicitly here. Webhook delivery for this
        org rides the platform ("Your account") endpoint — see
        docs/architecture/billing-and-vat.md.
        """
        if not request.user.is_superuser:
            self.message_user(request, "Superuser required.", level=messages.ERROR)
            return
        # The settings default is a "test_..." placeholder; real Stripe account
        # ids always start with acct_. Never bind a placeholder to an org.
        if not settings.STRIPE_ACCOUNT.startswith("acct_"):
            self.message_user(
                request,
                f"STRIPE_ACCOUNT is not configured ({settings.STRIPE_ACCOUNT!r} is a placeholder) — refusing to bind.",
                level=messages.ERROR,
            )
            return
        if queryset.count() != 1:
            self.message_user(request, "Select exactly one organization.", level=messages.ERROR)
            return
        org = queryset.get()
        if org.stripe_account_id:
            self.message_user(
                request, f"{org.slug} already has a Stripe account ({org.stripe_account_id}).", level=messages.ERROR
            )
            return
        apply_stripe_status(
            org,
            charges_enabled=True,
            details_submitted=True,
            account_id=settings.STRIPE_ACCOUNT,
            source="admin",
            ref=uuid.uuid4().hex,
            emit=False,
        )
        self.message_user(request, f"{org.slug} bound to platform Stripe account.", level=messages.SUCCESS)

    @admin.action(description="Unbind platform Stripe account (superuser only)")
    def unbind_platform_stripe_account(self, request: HttpRequest, queryset: QuerySet[models.Organization]) -> None:
        """Clear a platform-account binding. Refuses to touch real Connect accounts."""
        if not request.user.is_superuser:
            self.message_user(request, "Superuser required.", level=messages.ERROR)
            return
        for org in queryset.order_by("pk"):
            if org.stripe_account_id != settings.STRIPE_ACCOUNT:
                self.message_user(
                    request, f"{org.slug} is not bound to the platform account — skipped.", level=messages.WARNING
                )
                continue
            apply_stripe_status(
                org,
                charges_enabled=False,
                details_submitted=False,
                account_id=None,
                source="admin",
                ref=uuid.uuid4().hex,
                emit=False,
            )
            self.message_user(request, f"{org.slug} unbound from platform Stripe account.", level=messages.SUCCESS)

    @admin.action(description="Clear stale Stripe Connect account (superuser only)")
    def clear_stripe_connect_account(self, request: HttpRequest, queryset: QuerySet[models.Organization]) -> None:
        """Detach a stale Connect account so the org can re-onboard from scratch.

        Nothing is deleted at Stripe — this only drops the local link. Account
        status sync deliberately flags rather than clears the id (a misconfigured
        platform key would otherwise wipe every live connection), so an account
        that is genuinely gone at Stripe is unlinked here by a human.
        """
        if not request.user.is_superuser:
            self.message_user(request, "Superuser required.", level=messages.ERROR)
            return
        cleared = 0
        for org in queryset.exclude(stripe_account_id__isnull=True).order_by("pk"):
            apply_stripe_status(
                org,
                charges_enabled=False,
                details_submitted=False,
                account_id=None,
                source="admin",
                ref=uuid.uuid4().hex,
                emit=org.stripe_account_id != settings.STRIPE_ACCOUNT,  # bind/unbind of the platform account are silent
            )
            cleared += 1
        self.message_user(request, f"Cleared the Stripe Connect account of {cleared} organization(s).")

    def get_queryset(self, request: HttpRequest) -> QuerySet[models.Organization]:
        qs: QuerySet[models.Organization] = super().get_queryset(request)
        # Use subqueries to avoid Cartesian product from joining both tables
        members_subquery = (
            models.OrganizationMember.objects.filter(organization=OuterRef("pk"))
            .values("organization")
            .annotate(cnt=Count("id"))
            .values("cnt")
        )
        events_subquery = (
            models.Event.objects.exclude_templates()
            .filter(organization=OuterRef("pk"))
            .values("organization")
            .annotate(cnt=Count("id"))
            .values("cnt")
        )
        # Successful ticket sales, reached through ticket -> event -> organization.
        # Series-pass and membership payments live in separate tables and are not
        # counted here; this column is "tickets sold online", not total revenue.
        payments_subquery = (
            models.Payment.objects.filter(
                ticket__event__organization=OuterRef("pk"),
                status=models.Payment.PaymentStatus.SUCCEEDED,
            )
            .values("ticket__event__organization")
            .annotate(cnt=Count("id"))
            .values("cnt")
        )
        manual_events = models.Event.objects.manually_created().filter(organization=OuterRef("pk"))
        manual_events_subquery = manual_events.values("organization").annotate(cnt=Count("id")).values("cnt")
        last_created_subquery = manual_events.order_by("-created_at").values("created_at")[:1]
        return qs.annotate(
            _members_count=Subquery(members_subquery),
            _events_count=Subquery(events_subquery),
            _manual_events_count=Coalesce(Subquery(manual_events_subquery), 0),
            _last_event_created=Subquery(last_created_subquery),
            # Coalesced so orgs with no sales sort as 0 rather than clumping with NULLs.
            _payments_count=Coalesce(Subquery(payments_subquery), 0),
        )

    def owner_link(self, obj: models.Organization) -> str:
        return self.user_link(obj)

    owner_link.short_description = "Owner"  # type: ignore[attr-defined]

    @admin.display(description="Members", ordering="_members_count")
    def members_count(self, obj: models.Organization) -> int:
        return t.cast(int, getattr(obj, "_members_count", 0))

    @admin.display(description="Events (manual / all)", ordering="_manual_events_count")
    def events_count(self, obj: models.Organization) -> str:
        manual = getattr(obj, "_manual_events_count", 0) or 0
        total = getattr(obj, "_events_count", 0) or 0
        return f"{manual} / {total}"

    @admin.display(description="Last created", ordering="_last_event_created")
    def last_event_created(self, obj: models.Organization) -> datetime | str:
        return getattr(obj, "_last_event_created", None) or "—"

    @admin.display(description="City")
    def city_display(self, obj: models.Organization) -> str:
        return format_city(obj.city)

    @admin.display(description="Open")
    def open_on_revel(self, obj: models.Organization) -> str:
        return view_on_revel_link(frontend_url(f"/org/{obj.slug}"))

    @admin.display(description="View on Revel")
    def view_on_revel(self, obj: models.Organization | None) -> str:
        if obj is None or obj._state.adding:
            return "—"
        return view_on_revel_link(frontend_url(f"/org/{obj.slug}"))

    @admin.display(description="Payments", ordering="_payments_count")
    def payments_count(self, obj: models.Organization) -> int:
        return t.cast(int, getattr(obj, "_payments_count", 0))

    @admin.display(description="Source", ordering="attribution__utm_source")
    def acquisition_source(self, obj: models.Organization) -> str:
        attribution: models.TicketAttribution = obj.attribution or models.TicketAttribution()
        return attribution.get("utm_source", "—")

    @admin.display(description="Stripe", boolean=True)
    def stripe_connected(self, obj: models.Organization) -> bool:
        return obj.is_stripe_connected

    @admin.display(description="VAT")
    def vat_status(self, obj: models.Organization) -> str:
        if not obj.vat_id:
            return "—"
        if obj.vat_id_validated:
            icon = mark_safe('<span style="color: green;">&#10004;</span>')  # green checkmark
        else:
            icon = mark_safe('<span style="color: red;">&#10008;</span>')  # red cross
        return format_html("{} {}", icon, obj.vat_id)


@admin.register(models.OrganizationContactMessage)
class OrganizationContactMessageAdmin(ModelAdmin, OrganizationLinkMixin):  # type: ignore[misc]
    """Admin for OrganizationContactMessage (public contact-form submissions).

    Read-only: messages are user-submitted records kept for support/moderation,
    never edited from the admin.
    """

    list_display = ["__str__", "organization_link", "sender_link", "sender_email_snapshot", "subject", "created_at"]
    list_filter = ["created_at", ("organization", AutocompleteSelectFilter)]
    list_filter_submit = True
    list_select_related = ["organization", "sender"]
    search_fields = ["organization__name", "sender_email_snapshot", "subject", "message", "sender__username"]
    readonly_fields = [
        "organization",
        "sender",
        "sender_email_snapshot",
        "subject",
        "message",
        "created_at",
        "updated_at",
    ]
    date_hierarchy = "created_at"

    @admin.display(description="Sender")
    def sender_link(self, obj: models.OrganizationContactMessage) -> str:
        if not obj.sender:
            return "—"
        url = reverse("admin:accounts_reveluser_change", args=[obj.sender.id])
        return format_html('<a href="{}">{}</a>', url, obj.sender.username)

    def has_add_permission(self, request: HttpRequest) -> bool:
        """Contact messages are created via the public API, never in the admin."""
        return False


@admin.register(models.OrganizationQuestionnaire)
class OrganizationQuestionnaireAdmin(ModelAdmin, OrganizationLinkMixin):  # type: ignore[misc]
    list_display = ["__str__", "organization_link", "questionnaire_link"]
    list_select_related = ["organization", "questionnaire"]
    autocomplete_fields = ["organization", "questionnaire"]
    filter_horizontal = ["event_series", "events"]

    def questionnaire_link(self, obj: models.OrganizationQuestionnaire) -> str:
        url = reverse("admin:questionnaires_questionnaire_change", args=[obj.questionnaire.id])
        return format_html('<a href="{}">{}</a>', url, obj.questionnaire.name)

    questionnaire_link.short_description = "Questionnaire"  # type: ignore[attr-defined]


@admin.register(models.MembershipTier)
class MembershipTierAdmin(ModelAdmin, OrganizationLinkMixin):  # type: ignore[misc]
    """Admin for MembershipTier model."""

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
        from events.service.blacklist_service import lock_organization_for_staff_changes
        from events.utils.membership_access import is_banned_status

        if change:
            member_status.save_member_edit(form)
            return
        if is_banned_status(obj.status):
            lock_organization_for_staff_changes(obj.organization)
        super().save_model(request, obj, form, change)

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


class OrganizationTokenForm(EditGuardForm):
    """Keep the grants of an organization token valid, as the token API does (#1637)."""

    def clean(self) -> dict[str, t.Any] | None:
        """Refuse a token that grants nothing.

        The check runs on add, or when a grant field changed. A legacy row with both grants off stays editable
        (for example to expire it), as ``OrganizationToken.clean`` does not check this.
        """
        cleaned_data = super().clean()
        if cleaned_data is None or not {"grants_membership", "grants_staff_status"} <= cleaned_data.keys():
            return cleaned_data
        touched = self.instance._state.adding or {"grants_membership", "grants_staff_status"} & set(self.changed_data)
        if touched and not cleaned_data["grants_membership"] and not cleaned_data["grants_staff_status"]:
            self.add_error("grants_membership", GRANT_INVARIANT_MESSAGE)
        return cleaned_data

    def _update_errors(self, errors: ValidationError) -> None:
        """Show a model error on a read-only field (a personal invitation's tier) as a form error, not a 500.

        Django raises ``ValueError`` for a model error keyed to a field the form does not have.
        """
        if hasattr(errors, "error_dict"):
            for name in [n for n in errors.error_dict if n != NON_FIELD_ERRORS and n not in self.fields]:
                errors.error_dict.setdefault(NON_FIELD_ERRORS, []).extend(errors.error_dict.pop(name))
        super()._update_errors(errors)  # type: ignore[misc]  # a private ModelForm hook, absent from django-stubs


@admin.register(models.OrganizationToken)
class OrganizationTokenAdmin(SaveEditedFieldsMixin, ModelAdmin, UserLinkMixin, OrganizationLinkMixin):  # type: ignore[misc]
    """Admin for OrganizationToken model.

    ``uses`` is counted by the claim service with an ``F()`` update, so it is read-only, a save writes only the form
    fields, and ``EditGuardForm`` refuses a save over a value that changed after the page opened (#1633).
    """

    form = OrganizationTokenForm

    list_display = [
        "name",
        "organization_link",
        "issuer_link",
        "grants_membership",
        "grants_staff_status",
        "tier_name",
        "uses_display",
        "expires_at",
        "created_at",
    ]
    list_select_related = ["organization", "issuer", "membership_tier"]
    list_filter = [
        ("organization", AutocompleteSelectFilter),
        "grants_membership",
        "grants_staff_status",
        "expires_at",
        "created_at",
    ]
    list_filter_submit = True
    search_fields = ["name", "organization__name", "issuer__username"]
    autocomplete_fields = ["organization", "issuer", "membership_tier"]
    readonly_fields = ["id", "uses", "invitee", "invitation_notified_at", "created_at", "updated_at"]
    date_hierarchy = "created_at"

    # A personal invitation comes only from ``invite_member``; its grants cannot change afterwards (#1637).
    invitation_locked_fields = (
        "grants_membership",
        "grants_staff_status",
        "membership_tier",
        "max_uses",
        "organization",
    )

    def get_readonly_fields(self, request: HttpRequest, obj: models.OrganizationToken | None = None) -> t.Sequence[str]:
        """Make the grant fields of a personal invitation read-only."""
        readonly = list(super().get_readonly_fields(request, obj))
        if obj is not None and obj.invitee_id:
            readonly.extend(self.invitation_locked_fields)
        return readonly

    @admin.display(description="Tier")
    def tier_name(self, obj: models.OrganizationToken) -> str:
        return obj.membership_tier.name if obj.membership_tier else "—"

    @admin.display(description="Issuer")
    def issuer_link(self, obj: models.OrganizationToken) -> str:
        url = reverse("admin:accounts_reveluser_change", args=[obj.issuer.id])
        return format_html('<a href="{}">{}</a>', url, obj.issuer.username)

    @admin.display(description="Uses")
    def uses_display(self, obj: models.OrganizationToken) -> str:
        if obj.max_uses > 0:
            return f"{obj.uses} / {obj.max_uses}"
        return f"{obj.uses} / ∞"
