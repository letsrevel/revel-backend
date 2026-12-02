"""Operator events for an organization's Stripe status changes (#1681)."""

from events.models import Organization, OrganizationMilestone
from webhooks.service.operator_events import emit_stripe_status_changed


def on_organization_stripe_status_changed(
    organization: Organization, *, connected: bool, source: str, ref: str, emit: bool
) -> None:
    """Record the first connection and emit the operator event for a real connect or disconnect.

    Runs inside the row lock that ``apply_stripe_status`` holds. Silent plumbing (``emit=False``, the bind and
    unbind of the platform account) records and emits nothing.

    Args:
        organization: The locked organization, already updated.
        connected: True when it can take payments now.
        source: Where the change comes from.
        ref: Tells this change from the next (dedup key).
        emit: False to stay silent.
    """
    if not emit:
        return
    first = (
        OrganizationMilestone.record(organization, OrganizationMilestone.Kind.STRIPE_CONNECTED) if connected else False
    )
    emit_stripe_status_changed(organization, connected=connected, first=first, source=source, ref=ref)
