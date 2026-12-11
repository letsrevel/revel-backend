"""FAQ service (#1801).

Replaces the FAQ list of an event, an event series or an organization.
"""

import typing as t

from django.db import models, transaction
from django.shortcuts import get_object_or_404

from common.concurrency import check_if_match
from events.utils.faq import FaqEntry

M = t.TypeVar("M", bound=models.Model)


@transaction.atomic
def replace_faq(instance: M, entries: list[FaqEntry], *, if_match: str | None = None) -> M:
    """Replace the FAQ list of a row (full-array replace, order kept).

    Args:
        instance: The event, event series or organization to update. The function locks and re-reads it.
        entries: The validated FAQ entries. They become the new list in the given order.
        if_match: The ``If-Match`` header value. It is compared with the locked row before the write.
            ``None`` or an empty value skips the check.

    Returns:
        The locked and updated row.

    Raises:
        PreconditionFailedError: ``if_match`` is set and does not match the row.
    """
    locked = get_object_or_404(type(instance).objects.select_for_update(), pk=instance.pk)  # type: ignore[attr-defined]
    check_if_match(locked, if_match)
    locked.faq = [e.model_dump(mode="json") for e in entries]
    locked.save(update_fields=["faq", "updated_at"])  # full_clean re-validates via clean()
    return t.cast(M, locked)
