"""Delete a row and refuse with 409 when a new reference to it committed during the delete."""

from django.db import IntegrityError, connection, models, transaction
from django.utils.translation import gettext_lazy as _
from ninja.errors import HttpError


def delete_or_refuse_late_reference(obj: models.Model) -> None:
    """Delete ``obj``, and refuse with 409 when a row that refers to it committed during the delete.

    A transaction that links a row to ``obj`` takes at most ``FOR KEY SHARE`` on it. When that transaction commits
    after the collector read the related rows, the delete would fail at the request commit with an IntegrityError
    (a 500). Checking the deferred constraints right after the DELETE catches every such row: once the DELETE holds
    the row, a later reference waits for this transaction to end. See the lock order in docs/engineering-notes.md.

    Args:
        obj: The row to delete. The caller takes any other lock first.

    Raises:
        HttpError: 409, and nothing is deleted.
    """
    try:
        with transaction.atomic():
            obj.delete()
            connection.check_constraints()
    except IntegrityError:
        raise HttpError(
            409, str(_("Another change to the same item happened at the same time. Please try again."))
        ) from None
