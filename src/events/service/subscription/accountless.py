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
