"""Destination changes made by admins: enable or disable, and credential edits."""

import enum
import typing as t
from collections.abc import Iterable

from django.conf import settings
from django.db import transaction
from django.db.models import QuerySet
from django.http import Http404
from django.utils import timezone

from common.safe_http import SafeHTTPError, resolve_target
from webhooks.models import Delivery, Destination
from webhooks.owner_review import REASON_OWNERSHIP_TRANSFER, under_owner_review
from webhooks.providers.generic import previous_secret_expired
from webhooks.providers.pushover import validate_pushover_credentials
from webhooks.providers.registry import get_provider
from webhooks.service.attendee_names import counts_for_notice, restamp_if_notice_starts
from webhooks.service.delivery_outcome import ACTIVE
from webhooks.service.org_notifications import notify_destination_disabled
from webhooks.types import InvalidCredentialsError

if t.TYPE_CHECKING:
    from events.models import Organization

DISABLED_BY_ADMIN = "disabled by an admin"
DISABLED_BY_ORGANIZATION = "disabled by the organization"
DISABLED_BY_OWNERSHIP_TRANSFER = REASON_OWNERSHIP_TRANSFER
_ONLINE_CHECKED_FIELDS = ("app_token", "user_key")
# Keys the server owns. A caller cannot set them; only the service writes them.
SERVER_OWNED_KEYS = frozenset({"secret", "previous_secret", "previous_valid_until"})


def lock_organization_destinations(organizations: QuerySet["Organization"]) -> None:
    """Lock the webhook destinations of ``organizations`` (``FOR NO KEY UPDATE``, in pk order).

    An organization delete cascades to its destinations and deliveries. The cascade deletes the deliveries first.
    A disable locks the destination and then updates its deliveries. Without this lock, the two take the
    rows in opposite order and can deadlock (#1799). Call it after the organization lock.
    A single delete takes no chain lock after it. The admin bulk delete takes the Ticket, DiscountCode and Poll
    locks of a later organization after the destinations of an earlier one. That is safe: no path holds such a row
    and then locks a destination.
    """
    list(
        Destination.objects.select_for_update(no_key=True)
        .filter(organization__in=organizations)
        .order_by("pk")
        .values_list("pk", flat=True)
    )


def allow_private_targets(destination: Destination) -> bool:
    """Return True if a request to the destination may reach a private address.

    Only an operator destination that is not generic may do it, and only when the setting allows it.
    A customer URL never reaches a private address.
    """
    return bool(
        settings.WEBHOOKS_ALLOW_PRIVATE_TARGETS
        and destination.scope == Destination.Scope.OPERATOR
        and destination.provider != Destination.Provider.GENERIC
    )


_Row = t.TypeVar("_Row", Destination, Delivery)


def exclude_switched_off_providers(rows: QuerySet[_Row], *, field: str = "provider") -> QuerySet[_Row]:
    """Leave out the generic destinations while ``WEBHOOKS_GENERIC_ENABLED`` is off.

    ``field`` is the lookup path of the provider column, for a query that starts from a related model.
    """
    if settings.WEBHOOKS_GENERIC_ENABLED:
        return rows
    return rows.exclude(**{field: Destination.Provider.GENERIC})


def is_hidden(destination: Destination) -> bool:
    """Return True for a generic destination while ``WEBHOOKS_GENERIC_ENABLED`` is off. The owner cannot see it."""
    return destination.provider == Destination.Provider.GENERIC and not settings.WEBHOOKS_GENERIC_ENABLED


def set_enabled(destination: Destination, enabled: bool, *, reason: str = DISABLED_BY_ADMIN) -> None:
    """Enable or disable a destination.

    Disabling skips the open deliveries, so they are not sent after a later enable. ``reason`` is stored when disabling.
    Enabling a destination that was disabled also skips its open deliveries: a late fan-out insert can leave one on a
    disabled destination. Enabling an enabled destination keeps its queue.
    Enabling clears the failure counters, the pause and the owner review marker. A disable sets the marker from the
    review state before the call (``under_owner_review``), or to True for the transfer reason. Callers hold a fresh
    reload under the row lock.
    The write goes through ``save(update_fields=...)`` so the history keeps a row. Only the changed fields are saved,
    so a disable does not overwrite failure counters that the delivery engine wrote meanwhile (#1696).
    """
    with transaction.atomic():
        was_enabled = destination.enabled
        # On a disable the marker follows the review state, read before the reason changes: a reason-only row of an
        # older release keeps a real marker, and a stale marker on an enabled row is dropped (#1747).
        review = reason == DISABLED_BY_OWNERSHIP_TRANSFER or under_owner_review(destination)
        destination.enabled = enabled
        fields = ["enabled", "disabled_reason", "owner_review_required", "updated_at"]
        if enabled:
            if not was_enabled:
                Delivery.objects.filter(destination=destination, status__in=ACTIVE).update(
                    status=Delivery.Status.SKIPPED
                )
            destination.consecutive_failures = 0
            destination.first_failure_at = None
            destination.paused_until = None
            destination.disabled_reason = ""
            destination.owner_review_required = False
            fields += ["consecutive_failures", "first_failure_at", "paused_until"]
        else:
            destination.disabled_reason = reason
            destination.owner_review_required = review
            Delivery.objects.filter(destination=destination, status__in=ACTIVE).update(status=Delivery.Status.SKIPPED)
        destination.save(update_fields=fields)


def lock_enabled_state(destination: Destination) -> Destination:
    """Lock the destination row and reload its state into ``destination``. Return the locked row.

    Reloaded: ``enabled``, ``disabled_reason``, ``owner_review_required`` and the inputs of the attendee notice
    (``include_pii``, ``attendee_names_enabled_at``, ``attendee_names_terms_version``, ``event_types``). Call it
    inside a transaction, before a check on the admin lock, so a concurrent change cannot slip in between. The lock is
    ``FOR NO KEY UPDATE``: the primary key never changes, so delivery inserts (KEY SHARE) do not wait for it.

    Raises:
        Http404: The destination was deleted since the caller loaded it.
    """
    rows = (
        Destination.objects.select_for_update(no_key=True)
        .only(
            "enabled",
            "disabled_reason",
            "owner_review_required",
            "include_pii",
            "attendee_names_enabled_at",
            "attendee_names_terms_version",
            "event_types",
            "credentials",
        )
        .filter(pk=destination.pk)
    )
    locked = rows.first()
    if locked is None:  # Deleted since the caller loaded it.
        raise Http404
    destination.enabled, destination.disabled_reason = locked.enabled, locked.disabled_reason
    destination.owner_review_required = locked.owner_review_required
    destination.include_pii = locked.include_pii
    destination.attendee_names_enabled_at = locked.attendee_names_enabled_at
    destination.attendee_names_terms_version = locked.attendee_names_terms_version
    destination.event_types = locked.event_types
    return locked


def enable_restamping(destination: Destination) -> None:
    """Enable a destination and restart its attendee name window when it starts to count for the notice.

    Every enable path uses this. Call it inside a transaction that holds the enabled-state lock.
    """
    counted_before = counts_for_notice(destination)
    set_enabled(destination, True)
    if restamp_if_notice_starts(destination, counted_before):
        destination.save(update_fields=["attendee_names_enabled_at", "updated_at"])


class AdminEnableResult(enum.StrEnum):
    """What ``enable_by_admin`` did."""

    ENABLED = "enabled"
    OWNER_REVIEW = "owner_review"  # The admin lock is lifted, but the new owner must review it first.
    UNCHANGED = "unchanged"


def disable_by_admin(destination: Destination) -> None:
    """Disable a destination as a Revel admin. Its organization cannot enable it again.

    The owner of an organization destination is told once, when the admin lock starts. A destination that waits
    for the owner's review is already off, so it sends no notice. The review marker stays.

    Raises:
        Http404: The destination was deleted meanwhile.
    """
    with transaction.atomic():
        lock_enabled_state(destination)
        newly_locked = (
            destination.enabled or destination.disabled_reason != DISABLED_BY_ADMIN
        ) and not under_owner_review(destination)
        set_enabled(destination, False, reason=DISABLED_BY_ADMIN)
    if newly_locked and destination.scope == Destination.Scope.ORGANIZATION and not is_hidden(destination):
        notify_destination_disabled(destination, DISABLED_BY_ADMIN)


def enable_by_admin(destination: Destination) -> AdminEnableResult:
    """Enable a destination as a Revel admin. Return what happened.

    An organization enables its own destinations, so an organization destination is enabled here only while its
    reason, read on the locked row, is still the admin lock. If an ownership transfer happened under that lock,
    the admin lifts the lock but the destination stays off: it goes to the new owner's review and the owner is told.

    Raises:
        Http404: The destination was deleted meanwhile.
    """
    with transaction.atomic():
        lock_enabled_state(destination)
        is_org = destination.scope == Destination.Scope.ORGANIZATION
        if is_org and destination.disabled_reason != DISABLED_BY_ADMIN:
            return AdminEnableResult.UNCHANGED
        if not (is_org and under_owner_review(destination)):
            enable_restamping(destination)
            return AdminEnableResult.ENABLED
        destination.disabled_reason = DISABLED_BY_OWNERSHIP_TRANSFER
        destination.save(update_fields=["disabled_reason", "updated_at"])
    if not is_hidden(destination):
        notify_destination_disabled(destination, DISABLED_BY_OWNERSHIP_TRANSFER)
    return AdminEnableResult.OWNER_REVIEW


def apply_credentials(destination: Destination, submitted: dict[str, t.Any], clear: Iterable[str] = ()) -> None:
    """Merge the non-blank submitted values over the stored credentials and validate the result.

    A key in ``clear`` is set to None (a blank submitted value keeps the stored one, so it cannot clear).

    Set the normalised credentials and the target hint on ``destination``. Does not save. Pushover is asked
    online only when the app token or the user key changed.

    Raises:
        InvalidCredentialsError: The merged credentials are not valid. The message holds no secret.
        SafeHTTPError: The online Pushover check could not reach Pushover.
    """
    provider = get_provider(destination.provider)
    stored: dict[str, t.Any] = destination.get_credentials() if destination.credentials else {}
    accepted = {key: value for key, value in submitted.items() if key not in SERVER_OWNED_KEYS}
    merged = {**stored, **{key: value for key, value in accepted.items() if value not in (None, "")}}
    merged.update(dict.fromkeys(clear))
    if previous_secret_expired(merged, timezone.now()):
        merged["previous_secret"] = merged["previous_valid_until"] = None  # Drop an expired or unreadable pair.
    normalised = provider.validate_credentials(merged)
    if destination.provider == Destination.Provider.PUSHOVER and any(
        normalised[name] != stored.get(name) for name in _ONLINE_CHECKED_FIELDS
    ):
        validate_pushover_credentials(normalised)
    if destination.provider == Destination.Provider.GENERIC and normalised["url"] != stored.get("url"):
        _check_generic_target(normalised["url"])
    destination.set_credentials(normalised)
    destination.target_hint = provider.target_hint(normalised)


def _check_generic_target(url: str) -> None:
    """Resolve the URL of a generic destination and refuse a target that policy forbids.

    A refused or unresolvable target is a bad credential (400), not a provider outage.

    Raises:
        InvalidCredentialsError: The host does not resolve, or it resolves to an address that is not allowed.
    """
    try:
        resolve_target(url)
    except SafeHTTPError:
        raise InvalidCredentialsError("Invalid generic credentials: url target is not allowed") from None
