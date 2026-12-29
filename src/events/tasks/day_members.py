"""Clean-up of the data of people who did not check in (#2072)."""

import structlog
from celery import shared_task
from django.utils import timezone

from events.service import day_member_service

logger = structlog.get_logger(__name__)


@shared_task(name="events.erase_unconfirmed_day_members")
def erase_unconfirmed_day_members() -> int:
    """Delete the data that is due. Logs ids only."""
    erased = day_member_service.erase_due(timezone.now())
    if erased:
        logger.info("day_members_erased", count=len(erased), row_ids=[str(pk) for pk in erased])
    return len(erased)
