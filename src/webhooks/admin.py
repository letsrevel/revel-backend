"""Admin for webhook destinations.

Operators manage the operator-scope destinations here. Credentials are write-only: the form never shows a
stored value, and an empty field keeps it. Organization-scope destinations are view-only for superusers.
"""

import typing as t
import zoneinfo
from collections import Counter

from django import forms
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Q, QuerySet
from django.http import Http404, HttpRequest, HttpResponse, HttpResponseRedirect
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils.html import format_html, format_html_join
from django.utils.safestring import SafeString
from django.utils.translation import gettext_lazy as _
from unfold.admin import ModelAdmin
from unfold.decorators import action
from unfold.widgets import (
    UnfoldAdminCheckboxSelectMultipleWidget,
    UnfoldAdminIntegerFieldWidget,
    UnfoldAdminPasswordWidget,
    UnfoldAdminTextInputWidget,
    UnfoldBooleanWidget,
)

from common.safe_http import SafeHTTPError
from events.admin.base import EditGuardForm
from webhooks.catalog_operator import SUBSCRIBABLE_OPERATOR_TYPES
from webhooks.models import Delivery, Destination
from webhooks.owner_review import under_owner_review
from webhooks.service import destinations as destination_service
from webhooks.service.test_send import send_test
from webhooks.types import InvalidCredentialsError

if t.TYPE_CHECKING:
    from django_stubs_ext import StrPromise

KEEP_HELP = _("Leave empty to keep the stored value.")
DISCORD_FIELDS = {"discord_url": "url", "discord_thread_id": "thread_id"}
PUSHOVER_FIELDS = {"pushover_app_token": "app_token", "pushover_user_key": "user_key", "pushover_priority": "priority"}
SLACK_FIELDS = {"slack_url": "url"}
CLEAR_THREAD_FIELD = "discord_clear_thread_id"
CREDENTIAL_FIELDS = (*DISCORD_FIELDS, CLEAR_THREAD_FIELD, *PUSHOVER_FIELDS, *SLACK_FIELDS)
PROVIDER_FIELDS = {
    Destination.Provider.DISCORD: DISCORD_FIELDS,
    Destination.Provider.PUSHOVER: PUSHOVER_FIELDS,
    Destination.Provider.SLACK: SLACK_FIELDS,
}
RECENT_DELIVERIES = 20


def _shown_for(provider: Destination.Provider, names: t.Iterable[str]) -> dict[str, str]:
    """Map each credential field to the Alpine condition that shows it for ``provider``."""
    return dict.fromkeys(names, f"provider === '{provider.value}'")


# Unfold shows a credential row only when the provider select (in the same form) has its provider.
PROVIDER_CONDITIONS = {
    **_shown_for(Destination.Provider.DISCORD, (*DISCORD_FIELDS, CLEAR_THREAD_FIELD)),
    **_shown_for(Destination.Provider.PUSHOVER, PUSHOVER_FIELDS),
    **_shown_for(Destination.Provider.SLACK, SLACK_FIELDS),
}


def _secret_field(label: "StrPromise") -> forms.CharField:
    return forms.CharField(
        label=label, required=False, widget=UnfoldAdminPasswordWidget(render_value=False), help_text=KEEP_HELP
    )


class DestinationAdminForm(EditGuardForm):
    """Operator destination form. The credential fields are write-only and never filled from the stored value.

    ``EditGuardForm`` refuses a save over a value that changed after the page opened: the engine disables a
    destination and writes its health columns with ``QuerySet.update``, and a stale ``enabled`` must not undo that.
    """

    discord_url = _secret_field(_("Discord webhook URL"))
    discord_thread_id = forms.CharField(
        label=_("Discord thread id"), required=False, widget=UnfoldAdminTextInputWidget(), help_text=KEEP_HELP
    )
    discord_clear_thread_id = forms.BooleanField(
        label=_("Clear the Discord thread id"), required=False, widget=UnfoldBooleanWidget()
    )
    pushover_app_token = _secret_field(_("Pushover app token"))
    pushover_user_key = _secret_field(_("Pushover user key"))
    pushover_priority = forms.IntegerField(
        label=_("Pushover priority"),
        required=False,
        min_value=-2,
        max_value=1,
        widget=UnfoldAdminIntegerFieldWidget(),
        help_text=KEEP_HELP,
    )
    slack_url = _secret_field(_("Slack webhook URL"))
    event_types = forms.MultipleChoiceField(
        label=_("Event types"),
        required=False,
        choices=[(name, name) for name in SUBSCRIBABLE_OPERATOR_TYPES],
        widget=UnfoldAdminCheckboxSelectMultipleWidget(),
    )

    class Meta:
        model = Destination
        fields = [
            "name",
            "provider",
            "event_types",
            "summary_cadence",
            "summary_hour",
            "timezone",
            "send_empty_summary",
            "include_pii",
            "enabled",
        ]

    def _guarded_fields(self) -> dict[str, forms.Field]:
        """Never guard a credential: its hidden initial input would echo a typed secret on an error page."""
        return {name: f for name, f in super()._guarded_fields().items() if name not in CREDENTIAL_FIELDS}

    def __init__(self, *args: t.Any, **kwargs: t.Any) -> None:
        """Drop every field for an organization destination. Disable the provider of an existing destination."""
        super().__init__(*args, **kwargs)
        if self.instance.scope == Destination.Scope.ORGANIZATION:
            self.fields.clear()  # View-only: the admin makes every field read-only.
        elif not self.instance._state.adding and "provider" in self.fields:  # Absent when the user cannot change it.
            # Fixed after creation. Disabled, not readonly: Unfold builds its Alpine conditions from the form inputs.
            self.fields["provider"].disabled = True
        if "provider" in self.fields and self.instance.provider != Destination.Provider.GENERIC:
            # Generic is for organizations only: an operator destination never uses it.
            provider_field = t.cast(forms.ChoiceField, self.fields["provider"])
            choices = t.cast(t.Iterable[tuple[str, str]], provider_field.choices)
            provider_field.choices = [c for c in choices if c[0] != Destination.Provider.GENERIC]

    def clean_timezone(self) -> str:
        """Refuse a name that is not an IANA time zone: the summary task could not compute its periods."""
        value: str = self.cleaned_data["timezone"]
        if value not in zoneinfo.available_timezones():
            raise forms.ValidationError(_("Enter a valid IANA time zone, for example Europe/Vienna."))
        return value

    def clean(self) -> dict[str, t.Any]:
        """Merge the submitted credentials into the instance. A new destination needs credentials."""
        cleaned = super().clean() or {}
        if not self.fields:
            return cleaned
        provider = self.instance.provider or cleaned.get("provider")
        if not provider:
            return cleaned  # The provider field has its own error.
        self.instance.provider = provider
        mapping = PROVIDER_FIELDS[Destination.Provider(provider)]
        submitted = {key: cleaned.get(field) for field, key in mapping.items()}
        if not self.instance.credentials and not any(value not in (None, "") for value in submitted.values()):
            raise forms.ValidationError(_("Enter the credentials of the new destination."))
        clear = ("thread_id",) if provider == Destination.Provider.DISCORD and cleaned.get(CLEAR_THREAD_FIELD) else ()
        if clear and submitted.get("thread_id"):
            raise forms.ValidationError(_("Enter a new thread id or clear it, not both."))
        try:
            destination_service.apply_credentials(self.instance, submitted, clear=clear)
        except InvalidCredentialsError as exc:
            raise forms.ValidationError(str(exc)) from exc  # The message never holds a secret.
        except SafeHTTPError as exc:
            raise forms.ValidationError(
                str(_("Could not reach Pushover to validate the credentials ({}).")).format(type(exc).__name__)
            ) from exc
        return cleaned


@admin.register(Destination)
class DestinationAdmin(ModelAdmin):  # type: ignore[misc]
    """Webhook destinations. Model permissions apply; organization destinations are view-only."""

    form = DestinationAdminForm
    list_display = [
        "name",
        "scope",
        "organization",
        "provider",
        "target_hint",
        "enabled",
        "consecutive_failures",
        "paused_until",
    ]
    list_filter = ["scope", "provider", "enabled"]
    list_select_related = ["organization"]
    search_fields = ["name", "organization__name"]
    actions = ["disable_destinations", "enable_destinations", "send_test_selected"]
    actions_detail = ["send_test_detail"]
    readonly_fields = [
        "target_hint",
        "disabled_reason",
        "owner_review",
        "consecutive_failures",
        "first_failure_at",
        "paused_until",
        "recent_deliveries",
    ]
    conditional_fields = PROVIDER_CONDITIONS
    fieldsets = [
        (None, {"fields": ("name", "provider", "enabled")}),
        (_("Credentials"), {"fields": (*CREDENTIAL_FIELDS, "target_hint")}),
        (
            _("Events"),
            {
                "fields": (
                    "event_types",
                    "summary_cadence",
                    "summary_hour",
                    "timezone",
                    "send_empty_summary",
                    "include_pii",
                )
            },
        ),
        (
            _("Health"),
            {
                "fields": (
                    "disabled_reason",
                    "owner_review",
                    "consecutive_failures",
                    "first_failure_at",
                    "paused_until",
                )
            },
        ),
        (_("Recent deliveries"), {"fields": ("recent_deliveries",)}),
    ]

    def get_queryset(self, request: HttpRequest) -> QuerySet[Destination]:
        """Only superusers see organization destinations."""
        qs: QuerySet[Destination] = super().get_queryset(request)
        return qs if request.user.is_superuser else qs.filter(scope=Destination.Scope.OPERATOR)

    @staticmethod
    def _is_org(obj: t.Any) -> bool:
        """Tell if ``obj`` is an organization destination. Unfold passes the object id to detail-action checks."""
        if obj is not None and not isinstance(obj, Destination):
            return Destination.objects.filter(pk=obj, scope=Destination.Scope.ORGANIZATION).exists()
        return obj is not None and obj.scope == Destination.Scope.ORGANIZATION

    def has_change_permission(self, request: HttpRequest, obj: Destination | None = None) -> bool:
        """An organization destination is editable by superusers only (and every field is read-only)."""
        if self._is_org(obj) and not request.user.is_superuser:
            return False
        return bool(super().has_change_permission(request, obj))

    # Organization destinations belong to their organization, so this admin never deletes one.
    # ``has_delete_permission`` stays default on purpose: ``get_deleted_objects`` checks it on every cascaded
    # row, so refusing there would block the delete of an organization that has a destination.
    def delete_view(self, request: HttpRequest, object_id: str, extra_context: t.Any = None) -> HttpResponse:
        """Refuse the delete page and its POST for an organization destination."""
        if self._is_org(self.get_object(request, object_id)):
            raise PermissionDenied
        return super().delete_view(request, object_id, extra_context)  # type: ignore[no-any-return]

    def delete_queryset(self, request: HttpRequest, queryset: QuerySet[Destination]) -> None:
        """Refuse a bulk delete that selects an organization destination."""
        if queryset.filter(scope=Destination.Scope.ORGANIZATION).exists():
            raise PermissionDenied
        # One locked delete per row, in pk order (#1753): the lock comes before the cascade, as in a disable.
        for destination in queryset.order_by("pk"):
            self.delete_model(request, destination)

    def delete_model(self, request: HttpRequest, obj: Destination) -> None:
        """Lock the destination row before the cascade deletes its deliveries (#1753).

        A disable locks the destination, then updates the deliveries. The cascade deletes the deliveries first,
        so without this lock a concurrent disable and delete could deadlock.
        """
        try:
            with transaction.atomic():
                destination_service.lock_enabled_state(obj)
                obj.delete()
        except Http404:
            pass  # Already deleted by someone else.

    def change_view(
        self, request: HttpRequest, object_id: str, form_url: str = "", extra_context: t.Any = None
    ) -> HttpResponse:
        """Hide the delete button of an organization destination."""
        if self._is_org(self.get_object(request, object_id)):
            extra_context = {**(extra_context or {}), "show_delete": False}
        return super().change_view(request, object_id, form_url, extra_context)  # type: ignore[no-any-return]

    def get_fieldsets(self, request: HttpRequest, obj: Destination | None = None) -> list[t.Any]:
        """An organization destination shows no credential fields."""
        fieldsets = super().get_fieldsets(request, obj)
        if not self._is_org(obj):
            return list(fieldsets)
        return [
            (title, {**options, "fields": tuple(f for f in options["fields"] if f not in CREDENTIAL_FIELDS)})
            for title, options in fieldsets
        ]

    def get_readonly_fields(self, request: HttpRequest, obj: Destination | None = None) -> list[str]:
        """An organization destination is entirely read-only."""
        if self._is_org(obj):
            return [f for _title, options in self.get_fieldsets(request, obj) for f in options["fields"]]
        return list(self.readonly_fields)

    def save_model(self, request: HttpRequest, obj: Destination, form: forms.ModelForm, change: bool) -> None:  # type: ignore[type-arg]
        """Create operator destinations only. Save just the changed fields of an edit (#1718).

        A full save could revert the engine counters, or a credential, written by another process since the form
        loaded. ``enabled`` and ``provider`` are not saved here: ``enabled`` goes through the service.
        """
        if not change:
            obj.scope = Destination.Scope.OPERATOR
            obj.organization = None
            super().save_model(request, obj, form, change)
            return
        wanted = obj.enabled if "enabled" in form.changed_data else None
        if not form.changed_data:
            return  # Nothing to save. A full save could revert a secret rotation or counters written meanwhile.
        names = [
            n for n in form.changed_data if n in DestinationAdminForm.Meta.fields and n not in {"enabled", "provider"}
        ]
        if any(n in form.changed_data for n in CREDENTIAL_FIELDS):
            names += ["credentials", "target_hint"]  # The form's clean() wrote both on the instance.
        if names:
            obj.save(update_fields=[*names, "updated_at"])
        # The locked path. lock_enabled_state reloads ``obj.enabled``, so ``wanted`` is read first.
        if wanted is not None:
            if wanted:
                destination_service.enable_by_admin(obj)
            else:
                destination_service.disable_by_admin(obj)

    @admin.display(description=_("Owner review required"), boolean=True)
    def owner_review(self, obj: Destination | None) -> bool:
        """Show the same review rule the API and the enable check use, not the raw column."""
        return obj is not None and obj.scope == Destination.Scope.ORGANIZATION and under_owner_review(obj)

    @admin.display(description=_("Recent deliveries"))
    def recent_deliveries(self, obj: Destination | None) -> str | SafeString:
        """Show the last deliveries as a table. The payload is never shown."""
        if obj is None or not obj.pk:
            return "-"
        rows = (
            Delivery.objects.filter(destination=obj).select_related("event").order_by("-created_at")[:RECENT_DELIVERIES]
        )
        body = format_html_join(
            "",
            "<tr><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td>{}</td></tr>",
            (
                (
                    d.created_at.strftime("%Y-%m-%d %H:%M:%S"),
                    d.event.type,
                    d.status,
                    d.attempts,
                    d.last_status or "",
                    d.error_class,
                )
                for d in rows
            ),
        )
        if not body:
            return str(_("No deliveries yet."))
        head = format_html_join(
            "",
            "<th>{}</th>",
            (
                (label,)
                for label in (_("Created"), _("Event"), _("Status"), _("Attempts"), _("HTTP status"), _("Error"))
            ),
        )
        return format_html("<table><thead><tr>{}</tr></thead><tbody>{}</tbody></table>", head, body)

    def _report_test(self, request: HttpRequest, destination: Destination) -> None:
        result = send_test(destination)
        if result.ok:
            self.message_user(request, str(_("Test sent to {}.")).format(destination.name), messages.SUCCESS)
        else:
            self.message_user(
                request,
                str(_("Test to {} failed: {}")).format(destination.name, result.error_class),
                messages.ERROR,
            )

    @action(description=_("Disable selected destinations"), permissions=["change"])  # type: ignore[untyped-decorator]
    def disable_destinations(self, request: HttpRequest, queryset: QuerySet[Destination]) -> None:
        count = 0
        # The admin request is one transaction (ATOMIC_REQUESTS), so the row locks add up: lock in pk order (#1696).
        for destination in queryset.order_by("pk"):
            destination_service.disable_by_admin(destination)
            count += 1
        self.message_user(request, str(_("{} destinations disabled.")).format(count), messages.SUCCESS)

    @action(description=_("Enable selected destinations"), permissions=["change"])  # type: ignore[untyped-decorator]
    def enable_destinations(self, request: HttpRequest, queryset: QuerySet[Destination]) -> None:
        results = Counter[destination_service.AdminEnableResult]()
        # An organization enables its own destinations. Here a superuser only lifts an admin disable.
        lifted = Q(scope=Destination.Scope.ORGANIZATION, disabled_reason=destination_service.DISABLED_BY_ADMIN)
        for destination in queryset.filter(Q(scope=Destination.Scope.OPERATOR) | lifted).order_by("pk"):
            results[destination_service.enable_by_admin(destination)] += 1
        enabled = results[destination_service.AdminEnableResult.ENABLED]
        self.message_user(request, str(_("{} destinations enabled.")).format(enabled), messages.SUCCESS)
        if waiting := results[destination_service.AdminEnableResult.OWNER_REVIEW]:
            self.message_user(
                request, str(_("{} destinations are waiting for the owner's review.")).format(waiting), messages.WARNING
            )

    @action(description=_("Send a test notification"), permissions=["change"])  # type: ignore[untyped-decorator]
    def send_test_selected(self, request: HttpRequest, queryset: QuerySet[Destination]) -> None:
        for destination in queryset.filter(scope=Destination.Scope.OPERATOR):
            self._report_test(request, destination)

    @action(description=_("Send a test notification"), permissions=["change"], icon="notifications_active")  # type: ignore[untyped-decorator]
    def send_test_detail(self, request: HttpRequest, object_id: t.Any) -> HttpResponse:
        destination = self.get_queryset(request).filter(pk=object_id, scope=Destination.Scope.OPERATOR).first()
        change_url = reverse("admin:webhooks_destination_change", args=[object_id])
        if destination is None:
            return HttpResponseRedirect(change_url)
        if request.method != "POST":
            # A GET must not send anything: show a confirmation form that posts back here.
            context = {
                **self.admin_site.each_context(request),
                "title": _("Send a test notification"),
                "destination": destination,
                "opts": self.model._meta,
                "change_url": change_url,
            }
            return TemplateResponse(request, "admin/webhooks/send_test_confirm.html", context)
        self._report_test(request, destination)
        return HttpResponseRedirect(change_url)


@admin.register(Delivery)
class DeliveryAdmin(ModelAdmin):  # type: ignore[misc]
    """Read-only delivery log. It never shows destination credentials or the event payload."""

    list_display = [
        "event_type",
        "destination",
        "status",
        "attempts",
        "last_status",
        "error_class",
        "duration_ms",
        "created_at",
    ]
    list_filter = ["status", "destination"]
    list_select_related = ["event", "destination"]
    ordering = ["-created_at"]
    list_per_page = 50
    fields = [*list_display, "next_attempt_at"]
    readonly_fields = fields

    @admin.display(description="Event type", ordering="event__type")
    def event_type(self, obj: Delivery) -> str:
        """Return the type of the delivered event."""
        return obj.event.type

    def has_add_permission(self, request: HttpRequest) -> bool:
        """Deliveries are written by the engine only."""
        return False

    def has_change_permission(self, request: HttpRequest, obj: Delivery | None = None) -> bool:
        """Deliveries are read-only."""
        return False

    def has_delete_permission(self, request: HttpRequest, obj: Delivery | None = None) -> bool:
        """Retention deletes old deliveries, not the admin."""
        return False
