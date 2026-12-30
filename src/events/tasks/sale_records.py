"""The end of the 10 years that a sale record stays."""

from datetime import datetime

import structlog
from celery import shared_task
from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.db.models.functions import Coalesce
from django.utils import timezone

from events.models import PlatformFeeRecord, SaleRecordRefund

logger = structlog.get_logger(__name__)

SALE_RECORD_RETENTION_YEARS = 10


@shared_task(name="events.delete_expired_sale_records")
def delete_expired_sale_records() -> int:
    """Delete the sale records whose 10 years are over, with their refunds.

    The 10 years start at the end of the year of the latest of these dates: the sale, the end of the event, and
    the last refund. A sale of 2026 for an event of 2027 goes on 1 January 2038. The years are those of the
    server time zone (Vienna). While the event exists, its live end counts, so a record follows an event that
    moves. Then the copy counts. A record without sale data counts from the payment date.

    Returns:
        The number of records that were deleted.
    """
    # Every date of a record must be before the start of this year minus 10 years: its own year, then 10 full years.
    now = timezone.localtime(timezone=timezone.get_default_timezone())
    first_kept_year = now.year - SALE_RECORD_RETENTION_YEARS
    cutoff = datetime(first_kept_year, 1, 1, tzinfo=timezone.get_default_timezone())
    late_refund = SaleRecordRefund.objects.filter(record=OuterRef("pk"), succeeded_at__gte=cutoff)
    expired = PlatformFeeRecord.objects.annotate(
        sale_date=Coalesce("sold_at", "paid_at"), last_event_end=Coalesce("event__end", "event_end")
    ).filter(
        Q(last_event_end__isnull=True) | Q(last_event_end__lt=cutoff),
        Q(refunded_at__isnull=True) | Q(refunded_at__lt=cutoff),
        ~Exists(late_refund),
        sale_date__lt=cutoff,
    )
    with transaction.atomic():
        # A refund that commits meanwhile moves ``refunded_at``: the lock checks the record again after it.
        ids = list(expired.select_for_update(of=("self",)).order_by("pk").values_list("pk", flat=True))
        _total, by_model = PlatformFeeRecord.objects.filter(pk__in=ids).delete()
    count = by_model.get(PlatformFeeRecord._meta.label, 0)
    logger.info("expired_sale_records_deleted", count=count, cutoff=cutoff.isoformat())
    return count
