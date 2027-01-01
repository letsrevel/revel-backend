"""Guard: every field declared on a Django admin form uses an Unfold widget.

Plain Django widgets have no outline on the dark Unfold theme, so a declared field with one is hard to see.
A hidden input is never visible, so it is exempt.
The guard walks every registered ModelAdmin and its inlines, plus the admin forms that no ModelAdmin
registers (the admin action and view forms).
"""

import pytest
from django import forms
from django.contrib import admin
from unfold import widgets as unfold_widgets
from unfold.contrib.forms import widgets as unfold_contrib_widgets

from accounts.admin.referral_application import ReferralInviteForm
from notifications.admin import SystemAnnouncementForm

UNFOLD_WIDGETS = tuple(
    cls
    for module in (unfold_widgets, unfold_contrib_widgets)
    for cls in vars(module).values()
    if isinstance(cls, type) and cls.__module__ == module.__name__
)
STANDALONE_FORMS: tuple[type[forms.BaseForm], ...] = (ReferralInviteForm, SystemAnnouncementForm)
# Third-party admin forms we cannot change (django_celery_beat's PeriodicTaskForm uses plain widgets).
THIRD_PARTY_FORM_MODULES = ("django_celery_beat.",)


def _admin_forms() -> list[type[forms.BaseForm]]:
    found: set[type[forms.BaseForm]] = set(STANDALONE_FORMS)
    for model_admin in admin.site._registry.values():
        found.add(model_admin.form)
        found.update(inline.form for inline in model_admin.inlines)
    return sorted(found, key=lambda form: form.__qualname__)


def _own_fields(form_cls: type[forms.BaseForm]) -> dict[str, forms.Field]:
    """The fields the class declares itself. A field inherited from a base class is not ours to change."""
    declared: dict[str, forms.Field] = form_cls.declared_fields  # type: ignore[attr-defined]
    inherited = {id(field) for base in form_cls.__mro__[1:] for field in getattr(base, "declared_fields", {}).values()}
    return {name: field for name, field in declared.items() if id(field) not in inherited}


@pytest.mark.parametrize("form_cls", _admin_forms(), ids=lambda form_cls: form_cls.__qualname__)
def test_declared_fields_use_unfold_widgets(form_cls: type[forms.BaseForm]) -> None:
    if form_cls.__module__.startswith(THIRD_PARTY_FORM_MODULES):
        pytest.skip("third-party admin form")
    offenders = [
        f"{name} ({type(field.widget).__name__})"
        for name, field in _own_fields(form_cls).items()
        if not field.widget.is_hidden and not isinstance(field.widget, UNFOLD_WIDGETS)
    ]
    assert not offenders, f"{form_cls.__qualname__} declares fields with plain Django widgets: {offenders}"
