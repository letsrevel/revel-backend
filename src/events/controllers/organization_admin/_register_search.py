"""Search that reaches the member register only for session-authenticated callers."""

import typing as t
from dataclasses import replace

from django.db.models import BooleanField, QuerySet, Value
from ninja_extra.searching import Searching

from events.service.subscription.payment_ledger import RECORD_SEARCH_FIELDS, PaymentLedger

#: Annotation a route puts on its queryset to allow the register search fields.
REGISTER_SEARCH_MARKER = "register_search_enabled"


def allow_register_search(qs: QuerySet[t.Any], uses_app_token: bool) -> QuerySet[t.Any]:
    """Mark ``qs`` so :class:`RegisterAwareSearching` also searches the register fields (session callers only).

    The register is session-only, so an app token must not be able to probe it through a search.
    """
    if uses_app_token:
        return qs
    return t.cast(QuerySet[t.Any], qs.annotate(**{REGISTER_SEARCH_MARKER: Value(True, output_field=BooleanField())}))


class RegisterAwareSearching(Searching):
    """``Searching`` whose ``register_fields`` apply only to a queryset marked by :func:`allow_register_search`.

    Fails closed: with no marker the register fields are ignored.
    """

    def __init__(self, search_fields: list[str] | None = None, register_fields: list[str] | None = None) -> None:
        """Store the always-on and the session-only search fields."""
        super().__init__(search_fields=search_fields)
        self.register_fields = register_fields or []

    def searching_queryset(
        self, items: QuerySet[t.Any] | list[t.Any] | PaymentLedger, searching_input: t.Any
    ) -> t.Any:
        """Search, adding the register fields when the queryset carries the marker.

        A :class:`PaymentLedger` is searched in two parts: its records only by the Stripe fields they have.
        """
        if isinstance(items, PaymentLedger):
            return replace(
                items,
                live=self.searching_queryset(items.live, searching_input),
                records=Searching(search_fields=RECORD_SEARCH_FIELDS).searching_queryset(items.records, searching_input),
            )
        if isinstance(items, QuerySet) and REGISTER_SEARCH_MARKER in items.query.annotations:
            return Searching(search_fields=[*self.search_fields, *self.register_fields]).searching_queryset(
                items, searching_input
            )
        return super().searching_queryset(items, searching_input)
