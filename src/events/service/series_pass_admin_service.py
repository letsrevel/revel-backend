"""Series pass admin update, kept apart so that ``series_pass_service`` stays under the 1000-line cap (#1642).

The coverage locks (#1618) still apply: ``SeriesPass.clean``, run by ``full_clean`` on save, takes them.
"""

from django.db import transaction

from events.models import SeriesPass, TicketTier
from events.schema.series_pass import SeriesPassUpdateSchema
from events.service import ticket_service


def update_series_pass(series_pass: SeriesPass, payload: SeriesPassUpdateSchema) -> SeriesPass:
    """Update a series pass from the sent fields.

    Args:
        series_pass: The pass to update.
        payload: The update payload; only the fields that the client sent change.

    Returns:
        The updated pass.

    Raises:
        StripeNotConnectedError: If the update sets the payment method to ONLINE and the organization
            has no Stripe Connect.
        BillingInfoRequiredError: If the update sets ONLINE, platform fees apply and billing info is incomplete.
    """
    # An explicit null is left to full_clean (a 400 on the non-null field). A method that the pass already has is
    # not checked, so a legacy ONLINE pass stays editable when the form sends the unchanged method back.
    # Read the method from the row locked here, so a stale instance cannot skip the check (#1643).
    method = payload.model_dump(exclude_unset=True).get("payment_method")
    with transaction.atomic():
        locked = SeriesPass.objects.select_related("event_series__organization").select_for_update(of=("self",))
        locked_pass = locked.get(pk=series_pass.pk)
        if method is not None and method != locked_pass.payment_method:
            ticket_service.check_online_tier_prerequisites(
                locked_pass.event_series.organization, TicketTier.PaymentMethod(method)
            )
        # The same as update_db_instance, without its second fetch of the row that is already locked here.
        for field, value in payload.model_dump(exclude_unset=True).items():
            setattr(locked_pass, field, value)
        locked_pass.save()
        return locked_pass
