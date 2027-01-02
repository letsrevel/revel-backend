"""The end of the time that the tickets and passes of a deleted account stay (#2100)."""

import dataclasses

from celery import shared_task
from django.utils import timezone

from events.service import kept_holdings_cleanup

# ponytail: one run takes at most this many accounts, the oldest erasure first; the next run (one day later) takes
# the rest. An account that fails on each run keeps its place, so this many failing accounts would block the others.
# The same is true for an account row whose own deletion always fails (log ``kept_holdings_cleanup_row_queued_again``).
KEPT_HOLDINGS_BATCH = 200


@shared_task(name="events.remove_due_kept_holdings")
def remove_due_kept_holdings() -> dict[str, int]:
    """Remove the tickets and passes of erased accounts 120 days after their event.

    See :mod:`events.service.kept_holdings_cleanup` for the rules. The beat task is created switched off: an operator
    switches it on after the counts of the ``remove_due_kept_holdings`` command were checked.

    Returns:
        The counts of the run.

    Raises:
        RuntimeError: At the end of the run, when an account failed. The other accounts are done.
    """
    result = kept_holdings_cleanup.remove_due_kept_holdings(timezone.now(), limit=KEPT_HOLDINGS_BATCH)
    if result.failed:
        raise RuntimeError(f"The clean-up of {result.failed} accounts failed")
    return dataclasses.asdict(result)
