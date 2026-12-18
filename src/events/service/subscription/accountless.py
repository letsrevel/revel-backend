"""Guard for subscriptions that belong to a register entry and have no account (#1874)."""

from django.utils.translation import gettext_lazy as _
from ninja.errors import HttpError

from events.models import MembershipSubscription


def refuse_accountless(subscription: MembershipSubscription) -> None:
    """Refuse (400) an action an account-less subscription does not support.

    An account-less subscription is OFFLINE only. It allows create, payment record/update/void,
    cancel and uncancel. Pause, resume, revive and plan change need an account, so they call this first.
    """
    if subscription.user_id is None:
        raise HttpError(400, str(_("This action is not available for a subscription without an account.")))


def refuse_uncancel_of_ended_entry(subscription: MembershipSubscription) -> None:
    """Refuse (400) to re-arm an account-less subscription whose entry has ended or was merged away."""
    record = subscription.record
    if subscription.user_id is not None or record is None:
        return
    if record.valid_until is not None or record.merged_into_id is not None or record.ended_reason is not None:
        raise HttpError(400, str(_("This register entry has ended; open a new subscription instead.")))
