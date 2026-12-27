"""Marker values: each value names its field, so a failure says which field it is about.

A check that a value is absent proves nothing when the value was never stored. So :meth:`Markers.assert_absent`
accepts only values that :meth:`Markers.confirm_stored` has found in the database.
"""

import dataclasses
import enum
import json
import typing as t

from django.apps import apps
from django.db.models import Q, TextField
from django.db.models.functions import Cast


class Group(enum.Enum):
    """Whose value it is."""

    ME = "written by the person"
    ABOUT_ME = "written by staff about the person"
    OTHER = "about another person"
    HIDDEN = "about the person or the organization, never shown"
    SECRET = "a credential"


def json_text(value: str) -> str:
    """``value`` as it appears inside JSON text."""
    return json.dumps(value)[1:-1]


def contains(text: str, value: str) -> bool:
    """Whether ``value`` is in ``text`` (plain or JSON), in any case."""
    haystack = text.casefold()
    return value.casefold() in haystack or json_text(value).casefold() in haystack


@dataclasses.dataclass
class Markers:
    """The named marker values of one test world."""

    values: dict[str, tuple[Group, str]] = dataclasses.field(default_factory=dict)
    stored: set[str] = dataclasses.field(default_factory=set)

    def add(self, name: str, group: Group, value: t.Any) -> str:
        """Register ``value`` under ``name`` and return it as text."""
        text = str(value)
        assert text, f"{name} has no value"
        assert name not in self.values, f"{name} is registered twice"
        self.values[name] = (group, text)
        return text

    def names(self, *groups: Group) -> list[str]:
        """The names of the values in ``groups``."""
        return [name for name, (group, _) in self.values.items() if group in groups]

    def confirm_stored(self, name: str, model: str, field: str) -> None:
        """Check that ``model.field`` holds the value now. ``model`` is ``app_label.ModelName``."""
        value = self.values[name][1]
        rows = apps.get_model(model)._base_manager.annotate(marker_text=Cast(field, TextField()))
        found = rows.filter(Q(marker_text__icontains=value) | Q(marker_text__icontains=json_text(value))).exists()
        assert found, f"{name} is not in {model}.{field}: the test would prove nothing"
        self.stored.add(name)

    def assert_absent(self, text: str, *groups: Group, where: str = "the answer") -> None:
        """Check that no value of ``groups`` is in ``text``. Each one must be confirmed as stored."""
        names = self.names(*groups)
        assert names, "no marker in these groups"
        unconfirmed = sorted(set(names) - self.stored)
        assert not unconfirmed, f"never found in the database: {unconfirmed}"
        found = [name for name in names if contains(text, self.values[name][1])]
        assert not found, f"{where} contains {found}"

    def assert_present(self, text: str, *groups: Group, where: str = "the answer") -> None:
        """Check that every value of ``groups`` is in ``text``."""
        names = self.names(*groups)
        assert names, "no marker in these groups"
        missing = [name for name in names if not contains(text, self.values[name][1])]
        assert not missing, f"{where} does not contain {missing}"
