"""Hidden shown values: an admin page that was opened earlier writes only what the admin edited (#2144, #2150).

Kept apart from ``base.py``, which imports from here. This module must not import from ``events.admin``.
"""

import copy
import json
import typing as t

from django import forms
from django.core.exceptions import ValidationError
from django.db import models
from django.utils.functional import cached_property
from django.utils.translation import gettext_lazy as _

STALE_VALUE_MESSAGE = _("This value changed since you opened the page. Reload the page and make your change again.")

# The management-form input of a ``ShownRowsFormSet``: the shown values of all its rows.
SHOWN_INPUT = "SHOWN"


def _one_line_break_style(value: t.Any) -> str:
    """The text with every CRLF and CR changed to LF (a browser posts every line break as CRLF)."""
    return ("" if value is None else str(value)).replace("\r\n", "\n").replace("\r", "\n")


def _is_stale(field: forms.Field, initial: t.Any, posted_initial: t.Any) -> bool:
    """Whether the stored value differs from the hidden value of the page."""
    # A text field that keeps the default ``has_changed`` is cleaned on both sides, so the strip of the field and the
    # CRLF of the browser match. A field that overrides ``has_changed`` (for example ``JSONField``) keeps its own.
    if isinstance(field, forms.CharField) and type(field).has_changed is forms.Field.has_changed:
        clean = field.to_python
        try:
            return bool(
                clean(_one_line_break_style(field.prepare_value(initial)))
                != clean(_one_line_break_style(posted_initial))
            )
        except ValidationError:  # as ``Field.has_changed``: a value that does not parse counts as a change
            return True
    return field.has_changed(initial, posted_initial)


def is_removed_row(form: forms.BaseModelForm) -> bool:  # type: ignore[type-arg]
    """Whether a posted form is an inline row that the page showed and that another save removed.

    A new row may be empty (``empty_permitted``), and a single-object page has no prefix. A row that posts no primary
    key was not on the page: Django shows a refused page again without its last row when another row was removed. That
    row keeps Django's "required" error, because an edit of it would be lost.
    """
    if not form.is_bound or form.prefix is None or form.empty_permitted or not form.instance._state.adding:
        return False
    return bool(form.data.get(form.add_prefix(form._meta.model._meta.pk.name)))


def ignore_untouched_removed_row(form: forms.BaseModelForm) -> None:  # type: ignore[type-arg]
    """An untouched inline row that another save removed must not block the page. Django does not write it.

    Call it after ``full_clean``. A row that is ticked for deletion counts as untouched.
    """
    if is_removed_row(form) and set(form.changed_data) <= {"id", "DELETE"}:
        form.errors.clear()
        form.cleaned_data.clear()  # Else the formset counts it as a duplicate of a new row with the same values.


def _column(model: type[models.Model], name: str) -> str:
    return t.cast("models.Field[t.Any, t.Any]", model._meta.get_field(name)).attname


def _texts(values: dict[str, t.Any]) -> dict[str, str]:
    return {name: "" if value is None else str(value) for name, value in values.items()}


def _instance_value(instance: models.Model, name: str) -> t.Any:
    """The column value, or the sorted primary keys of a many-to-many field (``.all()`` uses a prefetch)."""
    if instance._meta.get_field(name).many_to_many:
        return ",".join(sorted(str(obj.pk) for obj in getattr(instance, name).all()))
    return getattr(instance, _column(type(instance), name))


def _instance_values(instance: models.Model, names: list[str]) -> dict[str, t.Any]:
    return {name: _instance_value(instance, name) for name in names}


def _valid_row(row: t.Any, names: list[str]) -> dict[str, str] | None:
    """The posted shown values of one row, or None when they are not a text for each of ``names``."""
    if not isinstance(row, dict) or set(row) != set(names):
        return None
    return row if all(isinstance(value, str) for value in row.values()) else None


def _parsed(text: str | None) -> t.Any:
    try:
        return json.loads(text or "")
    except ValueError:
        return None


class ShownValueField(forms.CharField):
    """A hidden copy of the value that the page showed. It is never an edit of the user."""

    widget = forms.HiddenInput

    def has_changed(self, initial: t.Any, data: t.Any) -> bool:
        return False


class ShownRowForm(forms.ModelForm):  # type: ignore[type-arg]
    """Refuse an edit of a row whose stored values differ from the ones that the page showed.

    The shown values of ``guarded_fields`` come from one of two places. An inline row takes them from its
    :class:`ShownRowsFormSet`, which has one input for all rows: Django refuses a POST with too many inputs
    (``DATA_UPLOAD_MAX_NUMBER_FIELDS``). A form of a single-object page declares a ``shown`` field
    (:class:`ShownValueField`) for its one row.

    The shown values are the initial values of a bound form, so only an edit on the page counts as a change, and
    an untouched inline row is not written. A single-object page is checked always. The stored values are the ones
    of the loaded instance, without a lock; see :meth:`_stored_values`.
    """

    guarded_fields: t.ClassVar[tuple[str, ...]] = ()

    def __init__(self, *args: t.Any, shown_rows: dict[str, t.Any] | None = None, **kwargs: t.Any) -> None:
        """Compare a bound form with the shown values.

        Args:
            *args: As ``ModelForm``.
            shown_rows: The posted shown values of the inline, by row primary key.
            **kwargs: As ``ModelForm``.
        """
        super().__init__(*args, **kwargs)
        self._shown_rows = shown_rows or {}
        # A field that is read-only, or that Django adds after this (an inline foreign key), is not guarded.
        self._guarded: list[str] = [name for name in self.guarded_fields if name in self.fields]
        if self.is_bound and (shown := self._shown()) is not None:
            self.initial.update(self._as_python(shown))
        if "shown" in self.fields and not self.instance._state.adding:
            self.fields["shown"].initial = json.dumps(_texts(_instance_values(self.instance, self._guarded)))

    @cached_property
    def changed_data(self) -> list[str]:
        """As Django, but a text that differs only in line breaks or edge spaces is not an edit."""
        return [
            name
            for name in super().changed_data
            if name not in self._guarded or _is_stale(self.fields[name], self[name].initial, self[name].data)
        ]

    def full_clean(self) -> None:
        stored = copy.copy(self.instance)  # ``_post_clean`` writes the posted values to the instance
        super().full_clean()
        ignore_untouched_removed_row(self)
        if self._is_untouched_row():
            self.errors.clear()
            self._use_stored_values(stored)

    def _use_stored_values(self, stored: models.Model) -> None:
        """Give an untouched row its stored values: the formset compares a new row with them for duplicates."""
        for name in self._guarded:
            if self._meta.model._meta.get_field(name).many_to_many:
                continue
            value = self.cleaned_data.get(name)
            # By column, so that only a changed or a missing link is loaded.
            if name not in self.cleaned_data or getattr(value, "pk", value) != getattr(stored, self._column(name)):
                self.cleaned_data[name] = getattr(stored, name)

    def _is_untouched_row(self) -> bool:
        """Whether this is an existing inline row that the admin did not edit or tick. Django does not write it.

        Its errors must not block the page, for example when an object that it links to was deleted meanwhile.
        """
        if self.prefix is None or self.instance._state.adding or self._shown() is None:
            return False
        ticked = "DELETE" in self.fields and self["DELETE"].data
        return not ticked and not self.has_changed()

    def clean(self) -> dict[str, t.Any] | None:
        cleaned_data = super().clean()
        if cleaned_data is None or self.instance._state.adding:
            return cleaned_data
        if self.prefix is not None and not self.has_changed():
            return cleaned_data
        stored = self._stored_values(cleaned_data)
        if stored is None or self._shown() != _texts(stored):
            self.add_error(None, STALE_VALUE_MESSAGE)
        return cleaned_data

    def _stored_values(self, cleaned_data: dict[str, t.Any]) -> dict[str, t.Any] | None:
        """The stored values to compare with the shown ones, or None when the row is gone.

        Override to read them under a lock.
        """
        return _instance_values(self.instance, self._guarded)

    def _column(self, name: str) -> str:
        return _column(self._meta.model, name)

    def _as_python(self, shown: dict[str, str]) -> dict[str, t.Any]:
        """The shown texts as the types of the model fields, which ``has_changed`` expects."""
        values: dict[str, t.Any] = {}
        for name, text in shown.items():
            model_field = t.cast("models.Field[t.Any, t.Any]", self._meta.model._meta.get_field(name))
            if model_field.many_to_many:
                values[name] = text.split(",") if text else []
                continue
            try:
                values[name] = model_field.to_python(text) if text else text
            except ValidationError:  # a forged value: ``clean`` refuses an edit, as it differs from the stored one
                continue
        return values

    def _shown(self) -> dict[str, str] | None:
        """The values that the page showed, or None when they are missing or malformed."""
        if "shown" in self.fields:
            return _valid_row(_parsed(self.data.get(self.add_prefix("shown"))), self._guarded)
        # By the posted primary key, never by the form index: rows can move or go between the two requests.
        pk = self.data.get(self.add_prefix(self._meta.model._meta.pk.name)) or ""
        return _valid_row(self._shown_rows.get(pk), self._guarded)


class ShownRowsFormSet(forms.BaseInlineFormSet):  # type: ignore[type-arg]
    """An inline of :class:`ShownRowForm` rows, with one hidden input for the shown values of all rows.

    The input is part of the management form, which the admin renders once per inline. A bound formset renders the
    posted text again, so a page that is shown again after an error keeps the values of the first ``GET``.
    """

    @cached_property
    def management_form(self) -> t.Any:
        """Add the input with the shown values."""
        form = super().management_form
        form.fields[SHOWN_INPUT] = forms.CharField(required=False, widget=forms.HiddenInput)
        if not self.is_bound:
            # ``get_queryset``, not ``forms``: the forms count themselves through the management form.
            names = self._guarded_names()
            rows = {str(obj.pk): _texts(_instance_values(obj, names)) for obj in self.get_queryset()}
            form.initial[SHOWN_INPUT] = json.dumps(rows, ensure_ascii=False)
        return form

    @cached_property
    def _shown_rows(self) -> dict[str, t.Any]:
        rows = _parsed(self.data.get(f"{self.prefix}-{SHOWN_INPUT}"))
        return rows if isinstance(rows, dict) else {}

    def _guarded_names(self) -> list[str]:
        """The guarded fields that the form of this request has."""
        form = t.cast("type[ShownRowForm]", self.form)
        return [name for name in form.guarded_fields if name in form.base_fields]

    def get_form_kwargs(self, index: int | None) -> dict[str, t.Any]:
        """Give each form the parsed shown values."""
        return {**super().get_form_kwargs(index), "shown_rows": self._shown_rows}

    def clean(self) -> None:
        """Refuse a POST without the shown values of each existing row, also when no row was edited."""
        names = self._guarded_names()
        pk = self.model._meta.pk.name  # type: ignore[union-attr]  # a concrete model has one
        posted = (self.data.get(f"{self.add_prefix(i)}-{pk}") or "" for i in range(self.initial_form_count()))
        if names and any(_valid_row(self._shown_rows.get(key), names) is None for key in posted):
            raise ValidationError(STALE_VALUE_MESSAGE)
        super().clean()
