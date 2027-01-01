# src/events/admin/base.py
"""Base admin components: mixins, forms, and inlines."""

import functools
import json
import typing as t
from uuid import UUID

from django import forms
from django.contrib import admin, messages
from django.contrib.admin.utils import unquote
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator
from django.db import transaction
from django.db.models import QuerySet
from django.http import HttpRequest
from django.urls import reverse
from django.utils.html import format_html
from django.utils.safestring import mark_safe
from django.utils.translation import gettext_lazy as _
from unfold.admin import TabularInline
from unfold.contrib.filters.admin import RangeDateFilter
from unfold.utils import parse_date_str
from unfold.widgets import UnfoldBooleanWidget

from accounts.utils.profile import normalized_name
from common.models import SiteSettings
from events import models
from events.admin import member_status
from events.admin.row_guard import (
    STALE_VALUE_MESSAGE,
    ShownRowForm,
    ShownRowsFormSet,
    ShownValueField,
    ignore_untouched_removed_row,
    is_removed_row,
)
from events.admin.row_guard import _is_stale as _is_stale  # re-exported for its test
from events.service.blacklist_service import lock_organization_for_staff_changes
from events.utils.membership_access import is_banned_status
from events.utils.refund_policy import MAX_CANCELLATION_DEADLINE_MINUTES, effective_cancellation_deadline_minutes
from events.utils.ticket_tier_groups import waitlist_group_message


def frontend_url(path: str) -> str:
    """Absolute Revel frontend URL for ``path`` (e.g. ``/org/my-slug``)."""
    return f"{SiteSettings.get_solo().frontend_base_url.rstrip('/')}{path}"


def format_city(city: t.Any) -> str:
    """Format a ``geo.City`` as ``"Name (Country)"``; em dash when there is none."""
    return f"{city.name} ({city.country})" if city else "—"


def view_on_revel_link(url: str | None) -> str:
    """Render a new-tab link to the Revel frontend, or an em dash when there is no URL."""
    if not url:
        return "—"
    return format_html('<a href="{}" target="_blank" rel="noopener">View ↗</a>', url)


class InclusiveRangeDateFilter(RangeDateFilter):  # type: ignore[misc]
    """``RangeDateFilter`` for DateTimeFields that includes the whole "to" day.

    Unfold compares ``field__lte=<date>``, which a DateTimeField reads as midnight, dropping
    everything created later that day. Comparing on ``__date`` (current timezone) fixes both ends.
    """

    def queryset(self, request: HttpRequest, queryset: QuerySet[t.Any]) -> QuerySet[t.Any] | None:
        filters: dict[str, t.Any] = {}
        value_from = self.used_parameters.get(f"{self.parameter_name}_from")
        if value_from and isinstance(value_from, str):
            filters[f"{self.parameter_name}__date__gte"] = parse_date_str(value_from)
        value_to = self.used_parameters.get(f"{self.parameter_name}_to")
        if value_to and isinstance(value_to, str):
            filters[f"{self.parameter_name}__date__lte"] = parse_date_str(value_to)
        try:
            return queryset.filter(**filters)
        except ValueError, ValidationError:
            return None


# --- Helper Mixins for Reusable Link Fields ---
class CreateOnlyFieldsMixin:
    """Disable ``create_only_fields`` on the change page; they stay editable on the add page (#1596).

    A disabled field ignores a posted value and keeps the stored one. It stays on the form, unlike
    ``readonly_fields``, so the form still checks the unique constraints that include it: a duplicate name is a
    form error, not a 500 from ``save()``.
    """

    create_only_fields: t.ClassVar[tuple[str, ...]] = ()

    def get_form(self, request: HttpRequest, obj: t.Any = None, change: bool = False, **kwargs: t.Any) -> t.Any:
        form = super().get_form(request, obj, change=change, **kwargs)  # type: ignore[misc]
        if obj is not None:
            for name in self.create_only_fields:
                if name in form.base_fields:  # a user without change permission gets a form with no fields
                    form.base_fields[name].disabled = True
        return form


def edited_fields(form: forms.BaseForm, skip: str | None = None) -> list[str]:
    """Names of the model columns that a saved ``form`` may write.

    These are the enabled form fields that are concrete, non-primary-key fields of the model, minus ``skip`` (the
    inline foreign key), plus every ``auto_now`` field (``updated_at``). All enabled fields are used, not only
    ``form.changed_data``: a model ``clean()`` can fill a field from another one (for example the venue and sector
    of a ticket from its seat), and such a field is on the form too. Readonly and disabled fields are never listed.
    """
    instance = form.instance  # type: ignore[attr-defined]
    concrete = {f.name for f in instance._meta.concrete_fields if not f.primary_key}
    names = [name for name, field in form.fields.items() if not field.disabled and name in concrete and name != skip]
    # Django stamps an ``auto_now`` field only when it is in ``update_fields``; a sweep finds changed rows by it.
    names += [f.name for f in instance._meta.concrete_fields if getattr(f, "auto_now", False) and f.name not in names]
    return names


class EditGuardForm(forms.ModelForm):  # type: ignore[type-arg]
    """Refuse a save that would revert a value which changed after the page opened (optimistic concurrency).

    Django reloads the object at ``POST``, but the posted values come from the page of the ``GET``. A service write
    in between (for example ``is_active`` set by a service, or a seat moved by the box office) would be put back
    silently. Each enabled field of an existing row renders a hidden ``initial-<name>`` input with the value of the
    ``GET`` (``show_hidden_initial``). On save, a field whose stored value differs from that hidden value is a form
    error, and the staff user must reload the page and make the change again. A missing hidden input is compared as
    an empty value, so it is stale when the field sees a change from the stored value. A form that is re-rendered
    after an error keeps the old hidden value, so the baseline stays the one of the first ``GET`` until a reload.

    Text fields are compared after the same clean-up on both sides: every line break style becomes LF, then the
    field's own ``to_python`` runs (it strips when the field strips). A browser changes every LF to CRLF on submit,
    and ``has_changed`` cleans only the posted side, so a plain comparison would refuse every save of a value with a
    line break or a space at an end.

    An inline row that another save removed does not block the page when the user did not change it. A change of
    such a row is refused.

    A digest of ``updated_at`` does not work here: services write with ``QuerySet.update`` and ``update_fields``,
    often without ``updated_at``. An inline row is checked only when the user changed it, so an untouched row that a
    service changed is not saved and the service write stays.

    Limits: on a ``POST``, ``changed_data`` runs ``to_python`` on each hidden initial value, so each guarded
    foreign key and many-to-many field of a form costs one more query (on the event page, for each inline row).
    ``save_m2m`` still replaces the whole set of a many-to-many field, and the race between the load and the save
    inside one request remains (see :class:`SaveEditedFieldsMixin` for the columns it writes).
    """

    def __init__(self, *args: t.Any, **kwargs: t.Any) -> None:
        """Ask each guarded field to render its hidden initial value."""
        super().__init__(*args, **kwargs)
        # A removed row has a new instance: only the posted hidden values can tell whether the user changed it.
        fields = self.fields if is_removed_row(self) else self._guarded_fields()
        for field in fields.values():
            field.show_hidden_initial = True

    def full_clean(self) -> None:
        super().full_clean()
        ignore_untouched_removed_row(self)

    def _guarded_fields(self) -> dict[str, forms.Field]:
        """The enabled, non-file fields of an existing row. ``disabled`` is read here, as it can change after init."""
        if self.instance._state.adding:
            return {}
        return {
            name: field
            for name, field in self.fields.items()
            if not field.disabled and not isinstance(field, forms.FileField)
        }

    def clean(self) -> dict[str, t.Any] | None:
        cleaned_data = super().clean()
        # An inline row (it has a prefix) is checked only when the user changed it.
        if self.prefix is not None and not self.has_changed():
            return cleaned_data
        for name, field in self._guarded_fields().items():
            if not field.show_hidden_initial:
                continue
            bound_field = self[name]
            posted_initial = self._widget_data_value(  # type: ignore[attr-defined]
                field.hidden_widget(), bound_field.html_initial_name
            )
            if _is_stale(field, bound_field.initial, posted_initial):
                self.add_error(
                    name,
                    STALE_VALUE_MESSAGE,
                )
        return cleaned_data


class SaveEditedFieldsMixin:
    """On a change save, write only the columns that the form edits.

    A plain ``obj.save()`` writes every column, also the ones that services change at the same time (counters such
    as ``quantity_sold``, ``status``, ``cancelled_at``). Such a write would put back the values that were read when
    the page opened. With ``update_fields`` the readonly and disabled fields are never written. PostgreSQL locks
    the row for the ``UPDATE``: it waits for a service write that is not yet committed, and then sets only the
    listed columns.

    Do not use it for a model whose ``save()`` writes columns that are not form fields (for example the end and
    location of an ``Event``, or a slug and an image).
    """

    def save_model(self, request: HttpRequest, obj: t.Any, form: t.Any, change: bool) -> None:
        if change:
            obj.save(update_fields=edited_fields(form))
        else:
            super().save_model(request, obj, form, change)  # type: ignore[misc]


class SaveEditedFieldsFormSetMixin:
    """Inline formset that saves an existing row with ``update_fields``; see :class:`SaveEditedFieldsMixin`."""

    def clean(self) -> None:
        """Ask for a reload when a page that was shown again left out a row: nobody can see the error of that row.

        Django leaves out the last row when another row was removed. Each row that is on the page posts its key. A
        row of a view-only inline has no errors, because Django does not validate it and never writes it.
        """
        super().clean()  # type: ignore[misc]
        pk = self.model._meta.pk.name  # type: ignore[attr-defined]
        if any(form.errors and not form.data.get(form.add_prefix(pk)) for form in self.initial_forms):  # type: ignore[attr-defined]
            raise ValidationError(STALE_VALUE_MESSAGE)

    def save_existing(self, form: t.Any, obj: t.Any, commit: bool = True) -> t.Any:
        obj = form.save(commit=False)
        if commit:
            obj.save(update_fields=edited_fields(form, skip=self.fk.name))  # type: ignore[attr-defined]
            form.save_m2m()
        return obj


class UserLinkMixin:
    """Mixin to add a link to a user."""

    def user_link(self, obj: t.Any) -> str:
        user = getattr(obj, "user", getattr(obj, "owner", None))
        url = reverse("admin:accounts_reveluser_change", args=[user.id])  # type: ignore[union-attr]
        return format_html('<a href="{}">{}</a>', url, user.username)  # type: ignore[union-attr]

    user_link.short_description = "User"  # type: ignore[attr-defined]


class OrganizationLinkMixin:
    """Mixin to add a link to an organization."""

    def organization_link(self, obj: t.Any) -> str | None:
        if not hasattr(obj, "organization") or not obj.organization:
            return None
        url = reverse("admin:events_organization_change", args=[obj.organization.id])
        return format_html('<a href="{}">{}</a>', url, obj.organization.name)

    organization_link.short_description = "Organization"  # type: ignore[attr-defined]


class EmailDeliveryAdminMixin:
    """Surfaces ``EmailDeliverableMixin`` delivery state and a retry action.

    Shared by the financial-document admins. Subclasses implement :meth:`_redeliver`
    to re-dispatch their model's delivery task. The retry action clears the terminal
    ``email_delivery_failed_at`` state (set when a document had no recipient / its org
    was deleted) and re-dispatches, so an operator can re-attempt once the recipient
    is fixed (issue #618).
    """

    # Fields to expose read-only on the change form (add to a "Delivery" fieldset).
    email_delivery_fields = ["email_sent_at", "email_delivery_failed_at", "email_delivery_error"]

    @admin.display(description="Delivery")
    def delivery_status(self, obj: t.Any) -> str:
        if obj.email_sent_at:
            return mark_safe('<span style="color: green;">Sent</span>')
        if obj.email_delivery_failed_at:
            return format_html(
                '<span style="color: red;">Undeliverable ({})</span>',
                obj.get_email_delivery_error_display(),
            )
        return mark_safe('<span style="color: gray;">Pending</span>')

    def _redeliver(self, obj: t.Any) -> None:
        """Re-dispatch the delivery task for ``obj``. Implemented per model."""
        raise NotImplementedError

    @admin.action(description="Retry delivery (clear undeliverable state)", permissions=["change"])
    def retry_delivery(self, request: HttpRequest, queryset: QuerySet[t.Any]) -> None:
        count = 0
        for obj in queryset.filter(email_delivery_failed_at__isnull=False):
            # clear_email_undeliverable() uses _base_manager.update() (no full_clean), so an
            # org_deleted document's null org FK doesn't block the clear.
            obj.clear_email_undeliverable()
            # Dispatch only after the surrounding ATOMIC_REQUESTS transaction commits, so the
            # worker can't read the still-flagged row before the cleared state lands.
            transaction.on_commit(functools.partial(self._redeliver, obj))
            count += 1
        self.message_user(request, f"Re-dispatched delivery for {count} document(s).", messages.SUCCESS)  # type: ignore[attr-defined]


class CreatedByDefaultMixin:
    """Attribute an admin-created row to the admin when ``created_by`` is left empty.

    ``created_by`` is ``blank=True`` so the row stays valid after its creator is deleted (SET_NULL).
    That must not let a new row be saved without a creator through the admin.
    """

    def save_model(self, request: HttpRequest, obj: t.Any, form: t.Any, change: bool) -> None:
        if not change and obj.created_by_id is None:
            obj.created_by = request.user
        super().save_model(request, obj, form, change)  # type: ignore[misc]


class EventLinkMixin:
    """Mixin to add a link to an event."""

    def event_link(self, obj: t.Any) -> str | None:
        if not hasattr(obj, "event") or not obj.event:
            return None
        url = reverse("admin:events_event_change", args=[obj.event.id])
        return format_html('<a href="{}">{}</a>', url, obj.event.name)

    event_link.short_description = "Event"  # type: ignore[attr-defined]


class VenueLinkMixin:
    """Mixin to add a link to a venue."""

    def venue_link(self, obj: t.Any) -> str | None:
        if not hasattr(obj, "venue") or not obj.venue:
            return None
        url = reverse("admin:events_venue_change", args=[obj.venue.id])
        return format_html('<a href="{}">{}</a>', url, obj.venue.name)

    venue_link.short_description = "Venue"  # type: ignore[attr-defined]


class LockStaffRowsMixin:
    """Lock the organization, then its staff rows, before Django loads the objects of a change POST (#2136).

    The API changes staff permissions under the same organization lock. So the forms load, compare and write values
    that no other save can change until the end of the transaction. A staff row lock also makes a removal wait.
    For the admin of ``Organization`` (all its staff rows) and of ``OrganizationStaff`` (that row).
    """

    def changeform_view(
        self, request: HttpRequest, object_id: str | None = None, form_url: str = "", extra_context: t.Any = None
    ) -> t.Any:
        view = super().changeform_view  # type: ignore[misc]
        if request.method != "POST" or object_id is None:
            return view(request, object_id, form_url, extra_context)
        with transaction.atomic():
            obj = self.get_object(request, unquote(object_id))  # type: ignore[attr-defined]
            if obj is not None and self.has_change_permission(request, obj):  # type: ignore[attr-defined]
                staff = models.OrganizationStaff.objects.select_for_update(of=("self",), no_key=True).order_by("pk")
                if isinstance(obj, models.OrganizationStaff):
                    lock_organization_for_staff_changes(obj.organization)
                    staff = staff.filter(pk=obj.pk)
                else:
                    lock_organization_for_staff_changes(obj)
                    staff = staff.filter(organization=obj)
                list(staff.values_list("pk", flat=True))
            return view(request, object_id, form_url, extra_context)


# --- Custom Forms ---
class OrganizationStaffForm(ShownRowForm):
    """Custom form to manage the 'permissions' JSONField for OrganizationStaff.

    ``shown_default`` holds the general permissions that the page showed. An edited row whose stored general
    permissions differ from it is refused, as in :class:`EditGuardForm`. It is one input per row and not one per
    checkbox, because Django refuses a POST with too many inputs (``DATA_UPLOAD_MAX_NUMBER_FIELDS``). The shown
    ``user`` is guarded as in :class:`ShownRowForm`.
    """

    guarded_fields = ("user",)

    shown_default = ShownValueField(required=False)

    # Dynamically create form fields for each default permission
    for key in models.PermissionMap.model_fields:
        locals()[f"default_{key}"] = forms.BooleanField(
            label=key.replace("_", " ").title(),
            required=False,
            widget=UnfoldBooleanWidget(),
        )

    class Meta:
        model = models.OrganizationStaff
        fields = "__all__"

    def __init__(self, *args: t.Any, **kwargs: t.Any) -> None:
        """Overriding init."""
        super().__init__(*args, **kwargs)
        if self.instance and self.instance.pk:
            # Populate form fields from the instance's permissions JSON
            default_perms = self._stored_default()
            self.fields["shown_default"].initial = json.dumps(default_perms, sort_keys=True)
            if self.is_bound and (not self.instance._state.adding or is_removed_row(self)):
                # An edit is a difference from the page, not from a value that was stored later.
                shown = self._shown_default()
                default_perms = default_perms if shown is None else shown
            for key in models.PermissionMap.model_fields:
                self.fields[f"default_{key}"].initial = default_perms.get(key, False)

    def _stored_default(self) -> dict[str, t.Any]:
        return t.cast(dict[str, t.Any], (self.instance.permissions or {}).get("default", {}))

    def _shown_default(self) -> dict[str, t.Any] | None:
        """The general permissions that the page showed, or None when the hidden value is missing or malformed."""
        try:
            shown = json.loads(self.data.get(self.add_prefix("shown_default")) or "")
        except ValueError:
            return None
        return shown if isinstance(shown, dict) else None

    def clean(self) -> dict[str, t.Any] | None:
        cleaned_data = super().clean()
        if not self.instance._state.adding and self.has_changed() and self._shown_default() != self._stored_default():
            if not self.non_field_errors():  # the stale ``user`` check may have said it already
                self.add_error(None, STALE_VALUE_MESSAGE)
        return cleaned_data

    def save(self, commit: bool = True) -> models.OrganizationStaff:
        # Reconstruct the 'permissions' dictionary before saving
        default_perms = {
            key: self.cleaned_data.get(f"default_{key}", False) for key in models.PermissionMap.model_fields
        }
        # Keep the stored event_overrides, as we don't manage them in this form. The row was loaded under the lock
        # of ``LockStaffRowsMixin``.
        current_overrides = (self.instance.permissions or {}).get("event_overrides", {})

        self.instance.permissions = {
            "default": default_perms,
            "event_overrides": current_overrides,
        }
        return t.cast(models.OrganizationStaff, super().save(commit))


class OrganizationMemberForm(ShownRowForm):
    """Keep a newer member status or tier (#2144), and refuse what ``update_member`` refuses (#2151).

    A member with a live subscription cannot be moved to another user or organization (#2153).

    See :class:`ShownRowForm`. A checked row is locked before it is compared, after its live subscriptions. The
    member page checks always.
    """

    _locked_row: dict[str, t.Any]

    # In the inline, Django adds ``organization`` after ``__init__`` and it is not editable there.
    guarded_fields = ("user", "organization", "status", "tier")

    shown = ShownValueField(required=False)  # the member page; the inline has one input for all rows

    class Meta:
        model = models.OrganizationMember
        fields = "__all__"

    def _stored_values(self, cleaned_data: dict[str, t.Any]) -> dict[str, t.Any] | None:
        # The organization before the member, as in the member services. A ban also removes the staff role.
        if is_banned_status(cleaned_data.get("status")):
            lock_organization_for_staff_changes(cleaned_data.get("organization") or self.instance.organization)
        # The subscriptions before the member: the stored pair and the posted one.
        user, organization = cleaned_data.get("user"), cleaned_data.get("organization")
        member_status.lock_row_subscriptions(
            [
                (self.instance.user_id, self.instance.organization_id),
                (
                    user.pk if user else self.instance.user_id,
                    organization.pk if organization else self.instance.organization_id,
                ),
            ]
        )
        stored = (
            models.OrganizationMember.objects.select_for_update(of=("self",))
            .filter(pk=self.instance.pk)
            .values_list(*(self._column(name) for name in self._guarded))
            .first()
        )
        if stored is None:
            return None
        self._locked_row = dict(zip(self._guarded, stored, strict=True))
        return self._locked_row

    def clean(self) -> dict[str, t.Any] | None:
        cleaned_data = super().clean()
        # Without errors, the stale check passed, and it read the locked row if status or tier was edited.
        if cleaned_data is not None and not self.instance._state.adding and not self.errors:
            locked = getattr(self, "_locked_row", {})
            for name, message in member_status.move_refusals(self, locked).items():
                self.add_error(name, message)
            if not self.errors and (refusal := member_status.refusal_of(self, locked)):
                self.add_error(None, refusal)
        return cleaned_data


class OrganizationMemberRowForm(OrganizationMemberForm):
    """A member row on the organization page: its shown values come from the formset."""

    shown = None  # type: ignore[assignment]  # removes the declared field


class OrganizationMemberFormSet(ShownRowsFormSet):
    """The member rows: locks in one order (#2144), a save through ``update_member`` (#2151), and a removal (#2152).

    ``pauses`` holds the rows that ``OrganizationAdmin`` pauses after the commit of the page.
    """

    pauses: list[member_status.DeferredPause]

    # Member pk to (user_id, organization_id): as loaded without a lock, and as stored under the lock.
    _loaded_pairs: dict[UUID, tuple[UUID, UUID]]
    _stored_pairs: dict[UUID, tuple[UUID, UUID]]
    _removals: dict[UUID, tuple[UUID, UUID]]

    def full_clean(self) -> None:
        """Lock the live subscriptions of all edited rows, then the rows in pk order, before any form compares."""
        if self.is_bound:
            edited = [form for form in self.initial_forms if form.has_changed()]
            # Before the forms are cleaned: then the instance gets the posted user, also in a ticked row.
            self._loaded_pairs = {f.instance.pk: (f.instance.user_id, f.instance.organization_id) for f in edited}
            member_status.lock_row_subscriptions(
                (user_id, self.instance.pk)
                for form in edited
                for user_id in (form.instance.user_id, self.data.get(form.add_prefix("user")))
            )
            stored = (
                models.OrganizationMember.objects.select_for_update(of=("self",))
                .filter(pk__in=[form.instance.pk for form in edited])
                .order_by("pk")
                .values_list("pk", "user_id", "organization_id")
            )
            self._stored_pairs = {pk: (user_id, organization_id) for pk, user_id, organization_id in stored}
        super().full_clean()

    def clean(self) -> None:
        """Refuse to remove a row that has another user than the one that the page showed (#2152)."""
        super().clean()
        for form in self.deleted_forms:
            stored = self._stored_pairs.get(form.instance.pk)
            if stored is None:  # the row is gone
                continue
            moved = stored != self._loaded_pairs[form.instance.pk]
            if "user" in self._guarded_names():
                moved = moved or (t.cast(ShownRowForm, form)._shown() or {}).get("user") != str(stored[0])
            if moved:
                raise ValidationError(STALE_VALUE_MESSAGE)

    def save_existing_objects(self, commit: bool = True) -> t.Any:
        """As Django, but the log entry of the page does not name a status that is not saved yet."""
        self.pauses = []
        self._removals = {}
        saved = super().save_existing_objects(commit)
        if self._removals:
            # The log entry of the page names the stored user, not the posted one.
            removed = {member.pk: member for member in member_status.remove_members(self._removals)}
            self.deleted_objects = [removed.get(obj.pk, obj) for obj in self.deleted_objects]
        paused = {pause.member_pk for pause in self.pauses}
        changed = (
            (obj, [name for name in fields if not (name == "status" and obj.pk in paused)])
            for obj, fields in self.changed_objects
        )
        self.changed_objects = [(obj, fields) for obj, fields in changed if fields]
        return saved

    def delete_existing(self, obj: t.Any, commit: bool = True) -> None:
        """Only note the row: ``save_existing_objects`` removes all noted rows together."""
        if commit:
            self._removals[obj.pk] = self._loaded_pairs[obj.pk]

    def save_existing(self, form: t.Any, obj: t.Any, commit: bool = True) -> t.Any:
        """Save a row as the member page does, but leave a pause (only the status) for after the commit."""
        obj = form.save(commit=False)
        if commit and (stored := member_status.save_member_edit(form, defer_pause=True)):
            self.pauses.append(member_status.DeferredPause(obj.pk, obj.user_id, stored, str(obj.user)))
        return obj


class PartialSaveRowsFormSet(SaveEditedFieldsFormSetMixin, ShownRowsFormSet):
    """The formset of a :class:`ShownRowForm` inline whose rows are saved with ``update_fields``."""


# --- Inlines ---
class OrganizationStaffInline(TabularInline):  # type: ignore[misc]
    model = models.OrganizationStaff
    form = OrganizationStaffForm
    formset = ShownRowsFormSet
    extra = 1
    autocomplete_fields = ["user"]
    fields = ["user", "shown_default"] + [f"default_{key}" for key in models.PermissionMap.model_fields]


class OrganizationMemberInline(TabularInline):  # type: ignore[misc]
    model = models.OrganizationMember
    form = OrganizationMemberRowForm
    formset = OrganizationMemberFormSet
    extra = 1
    autocomplete_fields = ["user", "tier"]
    fields = ["user", "status", "tier"]


class EventSeriesRowForm(ShownRowForm):
    """A series row on the organization page (#2154)."""

    guarded_fields = ("name", "slug")


class EventSeriesInline(TabularInline):  # type: ignore[misc]
    model = models.EventSeries
    form = EventSeriesRowForm
    formset = PartialSaveRowsFormSet
    extra = 1
    show_change_link = True
    # No inline delete: it would call ``obj.delete()`` and skip ``event_series_service.delete_event_series`` (#1499).
    can_delete = False
    fields = ["name", "slug"]
    prepopulated_fields = {"slug": ("name",)}


class OrganizationQuestionnaireRowForm(ShownRowForm):
    """A questionnaire row on the organization page (#2154)."""

    guarded_fields = (
        *("questionnaire", "event_series", "events", "questionnaire_type", "max_submission_age"),
        *("members_exempt", "per_event", "requires_evaluation"),
    )


class OrganizationQuestionnaireInline(TabularInline):  # type: ignore[misc]
    model = models.OrganizationQuestionnaire
    form = OrganizationQuestionnaireRowForm
    formset = PartialSaveRowsFormSet
    extra = 1
    autocomplete_fields = ["questionnaire"]
    filter_horizontal = ["events", "event_series"]

    def get_queryset(self, request: HttpRequest) -> QuerySet[models.OrganizationQuestionnaire]:
        """Prefetch the guarded many-to-many fields."""
        return t.cast(QuerySet[t.Any], super().get_queryset(request)).prefetch_related("events", "event_series")


class MembershipTierRowForm(ShownRowForm):
    """A tier row on the organization page (#2150)."""

    guarded_fields = ("name", "description")


class MembershipTierInline(TabularInline):  # type: ignore[misc]
    model = models.MembershipTier
    form = MembershipTierRowForm
    formset = PartialSaveRowsFormSet
    extra = 1
    fields = ["name", "kind", "description"]
    readonly_fields = ["kind"]  # immutable; inline-created tiers are always STANDARD (the model default)


class VenueRowForm(ShownRowForm):
    """A venue row on the organization page (#2154)."""

    guarded_fields = ("name", "slug", "capacity")


class VenueInline(TabularInline):  # type: ignore[misc]
    model = models.Venue
    form = VenueRowForm
    formset = PartialSaveRowsFormSet
    extra = 0
    show_change_link = True
    fields = ["name", "slug", "capacity"]
    prepopulated_fields = {"slug": ("name",)}


class VenueSectorInline(TabularInline):  # type: ignore[misc]
    model = models.VenueSector
    extra = 1
    fields = ["name", "code", "capacity", "display_order"]
    ordering = ["display_order", "name"]


class VenueSeatInline(TabularInline):  # type: ignore[misc]
    model = models.VenueSeat
    extra = 1
    fields = ["label", "row_label", "number", "is_accessible", "is_obstructed_view", "is_active"]
    ordering = ["row_order", "adjacency_index", "label"]


class TicketTierAdminForm(EditGuardForm):
    """Ticket tier admin form: the minutes field shows the effective deadline (#1768).

    The hours column is read-only. A row with only hours would show an empty minutes field that staff could not
    clear, and a row with stale minutes (written by the previous release) would show a deadline that is not the one
    in force. Seeding the initial value fixes both, and a cleared field is a change. The hidden initial input carries
    the same seeded value, so the stale check compares like with like.
    """

    def __init__(self, *args: t.Any, **kwargs: t.Any) -> None:
        """Show the effective deadline in the minutes field (a legacy hours-only row, or stale minutes)."""
        super().__init__(*args, **kwargs)
        tier = self.instance
        if not tier.pk:
            return
        effective = effective_cancellation_deadline_minutes(
            tier.cancellation_deadline_minutes, tier.cancellation_deadline_hours
        )
        if effective != tier.cancellation_deadline_minutes:
            self.initial["cancellation_deadline_minutes"] = effective

    def clean_cancellation_deadline_minutes(self) -> int | None:
        """Apply the API's ten-year bound to an edited deadline (a larger one would overflow the deadline date).

        Only an edit is checked: an untouched legacy deadline above the bound must not block unrelated saves.
        """
        value = t.cast(int | None, self.cleaned_data.get("cancellation_deadline_minutes"))
        if value is not None and "cancellation_deadline_minutes" in self.changed_data:
            MaxValueValidator(MAX_CANCELLATION_DEADLINE_MINUTES)(value)
        return value


def derive_deadline_hours(form: t.Any, is_new: bool) -> bool:
    """Set the deprecated hours column from the minutes field when the admin edits it (#1768).

    Returns:
        True when the hours column was set and so must be written too.
    """
    if not is_new and "cancellation_deadline_minutes" not in form.changed_data:
        return False
    minutes = form.instance.cancellation_deadline_minutes
    form.instance.cancellation_deadline_hours = None if minutes is None else minutes // 60
    return True


class TicketTierFormSet(SaveEditedFieldsFormSetMixin, forms.BaseInlineFormSet):  # type: ignore[type-arg]
    """Rejects new tiers when the parent Event is RSVP-only, incl. on the add page (#1295)."""

    def save_new(self, form: t.Any, commit: bool = True) -> t.Any:
        derive_deadline_hours(form, is_new=True)
        return super().save_new(form, commit)

    def save_existing(self, form: t.Any, obj: t.Any, commit: bool = True) -> t.Any:
        if not derive_deadline_hours(form, is_new=False):
            return super().save_existing(form, obj, commit)
        obj = form.save(commit=False)
        if commit:
            obj.save(update_fields=[*edited_fields(form, skip=self.fk.name), "cancellation_deadline_hours"])
            form.save_m2m()
        return obj

    def clean(self) -> None:
        super().clean()
        if self.instance.waitlist_open and any(
            (form.cleaned_data.get("people_per_ticket") or 1) > 1
            for form in self.forms
            if hasattr(form, "cleaned_data") and not form.cleaned_data.get("DELETE")
        ):
            # The model checks read the stored event, which a same-submit waitlist change has not reached yet.
            raise ValidationError(waitlist_group_message())
        if self.instance.requires_ticket:
            return
        if any(form.has_changed() and not form.cleaned_data.get("DELETE") for form in self.extra_forms):
            raise ValidationError(_("This event is RSVP-only and does not sell tickets."))


class GrantsTemporaryTierMixin:
    """Offer only TEMPORARY tiers in the ``grants_membership_tier`` picker (the model check yields a single message)."""

    def formfield_for_foreignkey(self, db_field: t.Any, request: HttpRequest, **kwargs: t.Any) -> t.Any:
        if db_field.name == "grants_membership_tier":
            kwargs["queryset"] = models.MembershipTier.objects.filter(kind=models.MembershipTier.Kind.TEMPORARY)
        return super().formfield_for_foreignkey(db_field, request, **kwargs)  # type: ignore[misc]


class TicketTierInline(GrantsTemporaryTierMixin, TabularInline):  # type: ignore[misc]
    model = models.TicketTier
    formset = TicketTierFormSet
    form = TicketTierAdminForm
    extra = 1
    # No inline delete: it would call ``obj.delete()`` and skip
    # ``ticket_tier_deletion_service.delete_ticket_tier`` (#1499).
    can_delete = False
    # quantity_sold: only the ticket services change the count (#1594). The deadline hours follow the minutes (#1768).
    # paused_by_tier_delete: only a membership tier delete sets it (#1837), as in the standalone admin.
    readonly_fields = ["quantity_sold", "cancellation_deadline_hours", "paused_by_tier_delete"]
    # raw_id: plain <select>s here enumerate every venue/sector/membership-tier in the DB
    # and fire one __str__ query per <option>, per row + empty form (#880).
    raw_id_fields = [
        "venue",
        "sector",
        "restricted_to_membership_tiers",
        "excluded_membership_tiers",
        "grants_membership_tier",
    ]

    def has_add_permission(self, request: HttpRequest, obj: models.Event | None = None) -> bool:
        """Block adding tiers to RSVP-only events, which sell nothing (#1295)."""
        if obj is not None and not obj.requires_ticket:
            return False
        return t.cast(bool, super().has_add_permission(request, obj))


class EventInvitationRowForm(ShownRowForm):
    """An invitation row on the event page (#2154)."""

    guarded_fields = (
        *("user", "waives_questionnaire", "waives_purchase", "overrides_max_attendees", "waives_membership_required"),
        *("waives_rsvp_deadline", "waives_apply_deadline", "custom_message", "tiers"),
    )


class EventInvitationInline(TabularInline):  # type: ignore[misc]
    model = models.EventInvitation
    form = EventInvitationRowForm
    formset = PartialSaveRowsFormSet
    extra = 1
    autocomplete_fields = ["user"]
    # raw_id: the tiers multi-select enumerates every TicketTier across all events,
    # one Event __str__ query per <option> (#880).
    raw_id_fields = ["tiers"]

    def get_queryset(self, request: HttpRequest) -> QuerySet[models.EventInvitation]:
        """Prefetch the guarded many-to-many field."""
        return t.cast(QuerySet[t.Any], super().get_queryset(request)).prefetch_related("tiers")


class EventRSVPRowForm(ShownRowForm):
    """An RSVP row on the event page (#2150)."""

    guarded_fields = ("user", "status", "note")


class EventRSVPInlineFormSet(PartialSaveRowsFormSet):
    """An RSVP that staff add on the event page is staff-made (#1795). An edit keeps the origin."""

    def save_new(self, form: t.Any, commit: bool = True) -> t.Any:
        form.instance.source = models.EventRSVP.Source.STAFF
        return super().save_new(form, commit=commit)


class EventRSVPInline(TabularInline):  # type: ignore[misc]
    model = models.EventRSVP
    form = EventRSVPRowForm
    formset = EventRSVPInlineFormSet
    extra = 1
    autocomplete_fields = ["user"]


def clear_pronouns_after_rename(form: t.Any, ticket: models.Ticket) -> None:
    """After a rename to a different name, clear the typed pronouns, as ``update_guest_name`` does (#2117)."""
    if normalized_name(form.initial.get("guest_name", "")) != normalized_name(ticket.guest_name):
        models.Ticket.objects.filter(pk=ticket.pk).update(guest_pronouns="")


class TicketInlineFormSet(SaveEditedFieldsFormSetMixin, forms.BaseInlineFormSet):  # type: ignore[type-arg]
    """Saves an existing ticket with ``update_fields``, so a service write to the status or a check-in is kept."""

    def save_existing(self, form: t.Any, obj: t.Any, commit: bool = True) -> t.Any:
        """Also clear the pronouns after a rename."""
        ticket = super().save_existing(form, obj, commit)
        if commit:
            clear_pronouns_after_rename(form, ticket)
        return ticket


class TicketInlineForm(EditGuardForm):
    """A row of a group (#1770) keeps one owner: ``user`` is disabled there (``status`` is disabled on every row).

    Per row, because the formset shares one form class. Disabled, not read-only, so the unique constraints that
    read the field are still checked.
    """

    def __init__(self, *args: t.Any, **kwargs: t.Any) -> None:
        """Disable ``user`` when the row is a member of a group."""
        super().__init__(*args, **kwargs)
        if self.instance.pk is not None and self.instance.group_id is not None:
            if "user" in self.fields:
                self.fields["user"].disabled = True


class TicketInline(TabularInline):  # type: ignore[misc]
    model = models.Ticket
    formset = TicketInlineFormSet
    form = TicketInlineForm
    extra = 0
    autocomplete_fields = ["user"]
    # raw_id: these rendered as plain <select>s over EVERY seat/venue/sector/discount
    # code/held pass in the DB, with one __str__ query per <option>, per ticket row +
    # empty form — thousands of queries on a seated event's change page (#880).
    raw_id_fields = ["venue", "sector", "seat"]
    exclude = ["note", "guest_pronouns"]  # the buyer's own words (#2116, #2117), for the organizer
    # Financial snapshots stay as written at purchase, same as on TicketAdmin.
    readonly_fields = [
        "id",
        "checked_in_at",
        "price_paid",
        "discount_amount",
        "offline_refund_amount",
        "refund_policy_snapshot",
        "attribution",
        "sale_source",
        "cancelled_at",
        "cancelled_by",
        "cancellation_source",
        "cancellation_reason",
        "checked_in_by",
        "discount_code",
        "held_pass",
        "file_content_hash",
        # Only the ticket services move a ticket to another tier (#1594). Readonly, not disabled: no unique
        # constraint reads it, and a form field would query the tier again for each row (#880).
        "tier",
    ]
    can_delete = False

    def get_queryset(self, request: HttpRequest) -> QuerySet[models.Ticket]:
        """Load what the readonly columns and ``Ticket.__str__`` show, so a row costs no extra query (#880)."""
        queryset: QuerySet[models.Ticket] = super().get_queryset(request)
        return queryset.select_related(
            "event", "tier__event", "user", "discount_code", "held_pass", "cancelled_by", "checked_in_by"
        )

    def has_add_permission(self, request: HttpRequest, obj: t.Any = None) -> bool:
        """Tickets are created by the checkout and box office services only (#1594)."""
        return False

    def get_formset(self, request: HttpRequest, obj: t.Any = None, **kwargs: t.Any) -> t.Any:
        """Disable status: only the ticket services change it, which keep the tier capacity (#1594).

        Disabled, not readonly, so the form still checks the unique constraints whose condition reads ``status``.
        """
        formset = super().get_formset(request, obj, **kwargs)
        if "status" in formset.form.base_fields:  # a user without change permission gets a form with no fields
            formset.form.base_fields["status"].disabled = True
        return formset


class EventWaitListRowForm(ShownRowForm):
    """A waitlist row on the event page (#2154)."""

    guarded_fields = ("user",)


class EventWaitListInline(TabularInline):  # type: ignore[misc]
    model = models.EventWaitList
    form = EventWaitListRowForm
    formset = PartialSaveRowsFormSet
    extra = 0
    autocomplete_fields = ["user"]
    readonly_fields = ["created_at"]


class WaitlistOfferRowForm(ShownRowForm):
    """A waitlist offer row on the event page (#2150)."""

    guarded_fields = ("user", "status", "expires_at", "is_cutoff_batch")


class WaitlistOfferInline(TabularInline):  # type: ignore[misc]
    """Inline display of waitlist offers on the Event page."""

    model = models.WaitlistOffer
    form = WaitlistOfferRowForm
    formset = PartialSaveRowsFormSet
    extra = 0
    fields = ("user", "status", "expires_at", "is_cutoff_batch", "batch_id", "created_at")
    # Without this, `user` rendered as a <select> over every registered user, once per
    # offer row + empty form (#880).
    autocomplete_fields = ["user"]
    readonly_fields = ("created_at", "batch_id")
    show_change_link = True


class SeriesPassTierLinkInline(TabularInline):  # type: ignore[misc]
    model = models.SeriesPassTierLink
    extra = 1
    autocomplete_fields = ["event", "tier"]
    fields = ["event", "tier"]
