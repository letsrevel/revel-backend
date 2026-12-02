"""Generic Stripe Connect helpers shared across bounded contexts.

Functions here operate on any model that inherits ``StripeConnectMixin``
(e.g. ``Organization``, ``RevelUser``).  Domain-specific logic (billing
autofill, URL construction) stays in each app's own service module.
"""

import typing as t
import uuid
from collections.abc import Callable

import stripe
import structlog
from django.conf import settings
from django.db import transaction
from django.utils.translation import gettext_lazy as _
from ninja.errors import HttpError
from pydantic import EmailStr

from common.models import StripeConnectMixin
from common.service.stripe_config import configure_stripe

logger = structlog.get_logger(__name__)

configure_stripe()


class _Unchanged:
    """Sentinel type: ``apply_stripe_status`` must leave ``stripe_account_id`` alone."""


UNCHANGED = _Unchanged()

# Listeners that react to a connected/disconnected transition, keyed by model class. ``common`` never imports apps,
# so an app registers its listener from ``AppConfig.ready``. A model without a listener (RevelUser) is a plain write.
_listeners: dict[type[StripeConnectMixin], Callable[..., None]] = {}


def register_stripe_status_listener(model: type[StripeConnectMixin], listener: Callable[..., None]) -> None:
    """Register ``listener(locked, *, connected, source, ref, emit)`` for status transitions of *model*."""
    _listeners[model] = listener


def apply_stripe_status(
    connectable: StripeConnectMixin,
    *,
    charges_enabled: bool,
    details_submitted: bool,
    source: str,
    ref: str,
    account_id: str | None | _Unchanged = UNCHANGED,
    emit: bool = True,
) -> bool:
    """Write the Stripe status of *connectable* and tell the registered listener about a real transition.

    A model without a listener gets a plain write on the instance. Otherwise the row is locked, so two
    writers see each other's result and exactly one of them observes the transition.

    Lock order (canonical): ``StripeWebhookEvent`` insert, Stripe API call (no row lock held), ``Organization``
    ``FOR NO KEY UPDATE`` (pk order when many), ``OrganizationMilestone`` insert, ``OutboundEvent`` insert.
    The Stripe call must never run while this lock is held.

    Args:
        connectable: The model instance. The written fields are copied back onto it.
        charges_enabled: The new ``stripe_charges_enabled``.
        details_submitted: The new ``stripe_details_submitted``.
        source: Where the change comes from (``webhook``, ``verify``, ``admin``).
        ref: A value that tells one change from the next (goes into the event dedup key).
        account_id: The new ``stripe_account_id``. Left alone when omitted.
        emit: False for silent plumbing (the bind and unbind of the platform account).

    Returns:
        False when nothing was written because the account changed under the lock (the status belongs to the
        old account). True otherwise, also for a model without a listener.
    """
    listener = _listeners.get(type(connectable))
    if listener is None:
        _save_status(connectable, charges_enabled, details_submitted, account_id)
        return True
    with transaction.atomic():
        locked = type(connectable)._default_manager.select_for_update(no_key=True, of=("self",)).get(pk=connectable.pk)
        if isinstance(account_id, _Unchanged) and locked.stripe_account_id != connectable.stripe_account_id:
            # The account was cleared or re-onboarded under us: this status belongs to the old account.
            logger.warning("stripe_status_skipped_account_changed", pk=str(connectable.pk), source=source)
            _copy_status(locked, connectable)  # The caller must not keep showing the old account.
            return False
        was = locked.is_stripe_connected
        _save_status(locked, charges_enabled, details_submitted, account_id)
        now = locked.is_stripe_connected
        if was != now:
            listener(locked, connected=now, source=source, ref=ref, emit=emit)
    _copy_status(locked, connectable)
    return True


def _copy_status(source: StripeConnectMixin, target: StripeConnectMixin) -> None:
    target.stripe_charges_enabled = source.stripe_charges_enabled
    target.stripe_details_submitted = source.stripe_details_submitted
    target.stripe_account_id = source.stripe_account_id


def _save_status(
    target: StripeConnectMixin, charges_enabled: bool, details_submitted: bool, account_id: str | None | _Unchanged
) -> None:
    fields = ["stripe_charges_enabled", "stripe_details_submitted"]
    target.stripe_charges_enabled = charges_enabled
    target.stripe_details_submitted = details_submitted
    if not isinstance(account_id, _Unchanged):
        target.stripe_account_id = account_id
        fields.append("stripe_account_id")
    target.save(update_fields=target._stripe_update_fields(*fields))


def get_account_details(account_id: str) -> stripe.Account:
    """Retrieve details for a connected Stripe account."""
    return stripe.Account.retrieve(account_id)


def create_connect_account(
    connectable: StripeConnectMixin,
    stripe_account_email: EmailStr,
    account_type: t.Literal["standard", "express"] = "standard",
) -> str:
    """Create a Stripe Connect account and persist the ID/email on *connectable*.

    Args:
        connectable: Any model with the ``StripeConnectMixin`` fields.
        stripe_account_email: Email address for the Stripe account.
        account_type: Stripe account type (``"standard"`` or ``"express"``).

    Returns:
        The new Stripe account ID.
    """
    account = stripe.Account.create(type=account_type, email=stripe_account_email)
    connectable.stripe_account_id = account.id
    connectable.stripe_account_email = stripe_account_email
    connectable.save(
        update_fields=connectable._stripe_update_fields("stripe_account_id", "stripe_account_email"),
    )
    return account.id


def create_account_link(account_id: str, refresh_url: str, return_url: str) -> str:
    """Create a one-time onboarding link for a Stripe Connect account.

    Args:
        account_id: The Stripe account ID to onboard.
        refresh_url: URL Stripe redirects to if the link expires.
        return_url: URL Stripe redirects to after onboarding completes.

    Returns:
        The onboarding URL.
    """
    account_link = stripe.AccountLink.create(
        account=account_id,
        refresh_url=refresh_url,
        return_url=return_url,
        type="account_onboarding",
    )
    return account_link.url


def sync_account_status(
    connectable: StripeConnectMixin, *, source: str = "verify", ref: str | None = None
) -> stripe.Account | None:
    """Fetch the latest status from Stripe and update *connectable* in place.

    Updates ``stripe_charges_enabled`` and ``stripe_details_submitted`` (through ``apply_stripe_status``, so a
    real connect or disconnect notifies the registered listener), then returns the raw ``stripe.Account`` so
    callers can inspect additional fields (e.g. billing details) without a second API call.

    If the stored account is not reachable with the platform key — deleted at
    Stripe, access revoked, or a stale/seeded ID — the connectable is flagged as
    not connected (both booleans reset) and ``None`` is returned, so callers
    report "needs re-onboarding" instead of blowing up with a 500.

    Args:
        connectable: The model to sync.
        source: Where the sync comes from (``verify``, ``webhook``).
        ref: Tells this sync from the next in the event dedup key. Defaults to a fresh random value.

    Returns:
        The ``stripe.Account``, or ``None`` if it is not accessible or if the account changed while it was
        fetched (the fetched status belongs to the old account and is not written).

    Raises:
        HttpError 400: If the connectable has no ``stripe_account_id``.
    """
    if connectable.stripe_account_id is None:
        raise HttpError(400, str(_("You must connect your Stripe account first.")))
    ref = ref or uuid.uuid4().hex
    # The platform account bound to an organization is plumbing, not a connection: never announce it.
    emit = connectable.stripe_account_id != settings.STRIPE_ACCOUNT
    # ponytail: the fetch happens before the row lock (a Stripe call must never hold it), so two concurrent syncs
    # can apply their results in the wrong order. Upgrade path: ``pg_advisory_xact_lock`` on the org id, taken
    # before the fetch.
    try:
        account = get_account_details(connectable.stripe_account_id)
    except (stripe.error.PermissionError, stripe.error.InvalidRequestError) as exc:
        # ponytail: we flag rather than clear ``stripe_account_id``. Clearing would be
        # irreversible and a misconfigured platform key (e.g. a test key in production)
        # would wipe every live connection on the first verify call. An account that is
        # genuinely gone at Stripe is unlinked by a superuser with the
        # "Clear stale Stripe Connect account" admin action (user & organization admin).
        # The message is not logged: Stripe embeds a truncated API key in it.
        logger.warning(
            "stripe_connect_account_inaccessible",
            stripe_account_id=connectable.stripe_account_id,
            error_type=type(exc).__name__,
        )
        apply_stripe_status(
            connectable, charges_enabled=False, details_submitted=False, source=source, ref=ref, emit=emit
        )
        return None
    applied = apply_stripe_status(
        connectable,
        charges_enabled=bool(account.charges_enabled),
        details_submitted=bool(account.details_submitted),
        source=source,
        ref=ref,
        emit=emit,
    )
    return account if applied else None
