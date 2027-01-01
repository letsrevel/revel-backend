# src/events/admin/member_rows.py
"""The member form of the member page, and the member rows of the organization page.

This module must not import from ``events.admin.base``, ``membership`` or ``organization``.
"""

import typing as t
from uuid import UUID

from django.core.exceptions import ValidationError
from unfold.admin import TabularInline

from events import models
from events.admin import member_status
from events.admin.row_guard import STALE_VALUE_MESSAGE, ShownRowForm, ShownRowsFormSet, ShownValueField
from events.service.blacklist_service import lock_organization_for_staff_changes
from events.utils.membership_access import is_banned_status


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

    def full_clean(self) -> None:
        """Lock the live subscriptions of all edited rows, then the rows in pk order, before any form compares."""
        if self.is_bound:
            # The form of a user who may delete but not change a member says "not changed", also for a ticked row.
            edited = [f for f in self.initial_forms if f.has_changed() or (self.can_delete and f["DELETE"].data)]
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
        removed: dict[UUID, models.OrganizationMember] = {}
        if commit:
            # First, so that an edited row can take the user of a removed one. ``full_clean`` holds all the locks.
            pks = [form.instance.pk for form in self.deleted_forms if not form.instance._state.adding]
            removed = {m.pk: m for m in member_status.remove_members({pk: self._loaded_pairs[pk] for pk in pks})}
        saved = super().save_existing_objects(commit)
        # The log entry of the page names the stored user, not the posted one.
        self.deleted_objects = [removed.get(obj.pk, obj) for obj in self.deleted_objects]
        paused = {pause.member_pk for pause in self.pauses}
        changed = (
            (obj, [name for name in fields if not (name == "status" and obj.pk in paused)])
            for obj, fields in self.changed_objects
        )
        self.changed_objects = [(obj, fields) for obj, fields in changed if fields]
        return saved

    def delete_existing(self, obj: t.Any, commit: bool = True) -> None:
        """Nothing to do: ``save_existing_objects`` already removed all ticked rows together."""

    def save_existing(self, form: t.Any, obj: t.Any, commit: bool = True) -> t.Any:
        """Save a row as the member page does, but leave a pause (only the status) for after the commit."""
        obj = form.save(commit=False)
        if commit and (stored := member_status.save_member_edit(form, defer_pause=True)):
            self.pauses.append(member_status.DeferredPause(obj.pk, obj.user_id, stored, str(obj.user)))
        return obj


class OrganizationMemberInline(TabularInline):  # type: ignore[misc]
    model = models.OrganizationMember
    form = OrganizationMemberRowForm
    formset = OrganizationMemberFormSet
    extra = 1
    autocomplete_fields = ["user", "tier"]
    fields = ["user", "status", "tier"]
