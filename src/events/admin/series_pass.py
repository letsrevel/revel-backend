# src/events/admin/series_pass.py
"""Admin classes for SeriesPass, SeriesPassTierLink, and HeldSeriesPass models."""

import re
import typing as t
from uuid import UUID

from django.contrib import admin
from django.contrib.admin.utils import unquote
from django.db import transaction
from django.http import HttpRequest, QueryDict
from unfold.admin import ModelAdmin

from events import models
from events.admin.base import (
    CreateOnlyFieldsMixin,
    EditGuardForm,
    EventLinkMixin,
    SaveEditedFieldsMixin,
    SeriesPassTierLinkInline,
    UserLinkMixin,
)
from events.admin.subscription import NoOwnDeleteMixin
from events.service import series_pass_service


def _posted_ids(post: QueryDict, pattern: re.Pattern[str]) -> dict[str, set[UUID]]:
    """The UUID values of the POST keys that match ``pattern``, grouped by its ``field`` group. Others are skipped."""
    ids: dict[str, set[UUID]] = {"series_pass": set(), "tier": set(), "event": set()}
    for key in post:
        if match := pattern.fullmatch(key):
            for value in post.getlist(key):
                try:
                    ids[match["field"]].add(UUID(value))
                except ValueError:
                    continue  # the form reports a bad value; there is no row to lock
    return ids


class TierLinkLockMixin:
    """Lock the rows of a series pass link submit, in the global order, before the form is validated (#1625).

    ``SeriesPassTierLink.clean`` reads the pass, the tier and the event. A concurrent change of one of them locks
    that row first (``events.utils.coverage_lock``), so this lock makes the two run one after the other, and the
    second one sees the committed state of the first. Django runs the view in one transaction; this block wraps
    it, so the locks hold to the end. Same pattern as ``EventAdmin.changeform_view``.
    """

    def tier_link_pass_ids(self, post: QueryDict, obj: t.Any) -> set[UUID]:
        """Return the pass ids to lock for this submit. They are locked first."""
        raise NotImplementedError

    def tier_link_row_ids(self, post: QueryDict, obj: t.Any) -> tuple[set[UUID], set[UUID]]:
        """Return the tier and event ids to lock. Called after the pass lock (see ``changeform_view``)."""
        raise NotImplementedError

    def changeform_view(
        self, request: HttpRequest, object_id: str | None = None, form_url: str = "", extra_context: t.Any = None
    ) -> t.Any:
        if request.method != "POST":
            return super().changeform_view(request, object_id, form_url, extra_context)  # type: ignore[misc]
        if "_saveasnew" in request.POST:
            object_id = None  # Django makes this POST an add (``_changeform_view``); lock and check it as one
        with transaction.atomic():
            obj = self.get_object(request, unquote(object_id)) if object_id else None  # type: ignore[attr-defined]
            if object_id is None:
                allowed = self.has_add_permission(request)  # type: ignore[attr-defined]
            else:
                allowed = obj is not None and self.has_change_permission(request, obj)  # type: ignore[attr-defined]
            if allowed:
                # The pass first: every writer that creates or repoints a link locks it, so the pass admin reads its
                # stored links after this point and no link of the pass can be moved meanwhile (a delete can still run).
                series_pass_service.lock_for_tier_links(self.tier_link_pass_ids(request.POST, obj), (), ())
                series_pass_service.lock_for_tier_links((), *self.tier_link_row_ids(request.POST, obj))
            return super().changeform_view(request, object_id, form_url, extra_context)  # type: ignore[misc]


@admin.register(models.SeriesPass)
class SeriesPassAdmin(TierLinkLockMixin, SaveEditedFieldsMixin, CreateOnlyFieldsMixin, ModelAdmin):  # type: ignore[misc]
    """Admin view for SeriesPass (season-ticket product on an EventSeries)."""

    form = EditGuardForm

    create_only_fields = ("event_series",)
    readonly_fields = ["quantity_sold"]  # only the series pass services change the count (#1594)

    list_display = [
        "name",
        "event_series",
        "price",
        "pro_rata_discount",
        "currency",
        "payment_method",
        "visibility",
        "is_active",
        "quantity_sold",
    ]
    list_select_related = ["event_series"]
    list_filter = ["payment_method", "visibility", "is_active"]
    search_fields = ["name", "event_series__name"]
    autocomplete_fields = ["event_series"]
    inlines = [SeriesPassTierLinkInline]

    _inline_key = re.compile(r"tier_links-(?P<index>\d+)-(?P<field>id|tier|event)")

    def tier_link_pass_ids(self, post: QueryDict, obj: models.SeriesPass | None) -> set[UUID]:
        """The pass itself; a new pass has no row to lock yet."""
        return {obj.pk} if obj is not None else set()

    def tier_link_row_ids(self, post: QueryDict, obj: models.SeriesPass | None) -> tuple[set[UUID], set[UUID]]:
        """The tier and the event of each posted inline row that differs from its stored link, or is new.

        The race-sensitive checks of ``SeriesPassTierLink.clean`` (the coverage gate and the stricter-tier rule) run
        only for a new or changed link, so an unchanged row needs no lock; the other checks read the tier and the
        event of every re-cleaned row without a lock. A name-only edit locks only the pass. The ``DELETE`` value is
        not read: Django decides it (and ignores it without delete permission), so a changed row is locked anyway.
        """
        forms: dict[str, dict[str, str]] = {}
        for key in post:
            if match := self._inline_key.fullmatch(key):
                forms.setdefault(match["index"], {})[match["field"]] = post.get(key, "")
        stored = (
            {
                str(pk): (str(tier_id), str(event_id))
                for pk, tier_id, event_id in obj.tier_links.values_list("pk", "tier_id", "event_id")
            }
            if obj is not None
            else {}
        )
        tiers: set[UUID] = set()
        events: set[UUID] = set()
        for form in forms.values():
            if stored.get(form.get("id", "")) == (form.get("tier"), form.get("event")):
                continue
            for value, ids in ((form.get("tier"), tiers), (form.get("event"), events)):
                try:
                    ids.add(UUID(value or ""))
                except ValueError:
                    continue  # the form reports a bad value; there is no row to lock
        return tiers, events


@admin.register(models.SeriesPassTierLink)
class SeriesPassTierLinkAdmin(TierLinkLockMixin, ModelAdmin, EventLinkMixin):  # type: ignore[misc]
    """Standalone admin for the SeriesPass<->tier mapping, also managed inline on SeriesPass."""

    list_display = ["series_pass", "event_link", "tier"]
    list_select_related = ["series_pass", "event", "tier"]
    search_fields = ["series_pass__name", "event__name", "tier__name"]
    autocomplete_fields = ["series_pass", "event", "tier"]

    _form_key = re.compile(r"(?P<field>series_pass|tier|event)")

    def tier_link_pass_ids(self, post: QueryDict, obj: models.SeriesPassTierLink | None) -> set[UUID]:
        """The posted pass, and the stored one of a changed link."""
        ids = _posted_ids(post, self._form_key)["series_pass"]
        if obj is not None:
            ids.add(obj.series_pass_id)
        return ids

    def tier_link_row_ids(self, post: QueryDict, obj: models.SeriesPassTierLink | None) -> tuple[set[UUID], set[UUID]]:
        """The posted tier and event, and the stored ones of ``obj`` (read before the lock).

        The posted ids are the ones ``SeriesPassTierLink.clean`` checks, so they are what the lock must cover.
        """
        posted = _posted_ids(post, self._form_key)
        if obj is not None:
            posted["tier"].add(obj.tier_id)
            posted["event"].add(obj.event_id)
        return posted["tier"], posted["event"]


@admin.register(models.HeldSeriesPass)
class HeldSeriesPassAdmin(SaveEditedFieldsMixin, NoOwnDeleteMixin, CreateOnlyFieldsMixin, ModelAdmin, UserLinkMixin):  # type: ignore[misc]
    """Admin view for HeldSeriesPass (a user's purchased series pass).

    The admin cannot add, move or delete a held pass: only the series pass services create one, change its status
    and give its place on the pass back (#1594, #1619). ``NoOwnDeleteMixin`` refuses the admin's own delete but
    keeps the cascade from a user delete.
    """

    # A held pass never moves to another pass or person, and only the services change its status. The admin cannot
    # add one, so these fields are always disabled; they stay on the form for its unique checks.
    create_only_fields = ("series_pass", "user", "status")
    form = EditGuardForm

    list_display = ["id", "series_pass", "user_link", "status", "price_paid", "created_at"]
    list_select_related = ["series_pass", "user"]
    list_filter = ["status"]
    search_fields = ["user__email", "holder_email", "series_pass__name"]
    autocomplete_fields = ["series_pass", "user"]
    readonly_fields = [
        "id",
        "holder_name",  # holder_name and holder_email are written only by the account erasure (#1476)
        "holder_email",
        "stripe_session_id",
        "price_paid",
        "attribution",
        "created_at",
        "updated_at",
    ]
    date_hierarchy = "created_at"

    def has_add_permission(self, request: HttpRequest) -> bool:
        """Held passes are created by the series pass service only: it counts the place on the pass (#1594)."""
        return False
