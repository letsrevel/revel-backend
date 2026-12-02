"""Destinations managed by an organization: create, update and delete.

A create and a target change tell the organization owner (see ``org_notifications``).
"""

import typing as t

from django.conf import settings
from django.db import transaction
from django.utils.translation import gettext as _

from common.safe_http import SafeHTTPError
from events.models import Organization
from webhooks import catalog
from webhooks.exceptions import (
    CredentialsCheckUnavailableError,
    DestinationChangedError,
    DestinationLimitError,
    DisabledByOperatorError,
    InvalidEventTypesError,
    ProviderMismatchError,
)
from webhooks.models import Destination
from webhooks.service.destinations import (
    DISABLED_BY_ADMIN,
    DISABLED_BY_ORGANIZATION,
    apply_credentials,
    lock_enabled_state,
    set_enabled,
)
from webhooks.service.org_notifications import ACTION_CREATED, ACTION_TARGET_CHANGED, notify_destination_changed
from webhooks.service.test_send import TEST_TYPE, TestResult, send_test


def _operator_locked() -> DisabledByOperatorError:
    return DisabledByOperatorError(str(_("A Revel admin disabled this destination. Contact Revel support.")))


def subscribable_org_event_types() -> frozenset[str]:
    """Return the catalog event types an organization can subscribe to. ``test.ping`` is not one of them."""
    return frozenset(
        name
        for name, spec in catalog.CATALOG.items()
        if Destination.Scope.ORGANIZATION in spec.scopes and name != TEST_TYPE
    )


def validate_event_types(types: list[str]) -> list[str]:
    """Remove duplicates (keep the order) and check every type is subscribable.

    Raises:
        InvalidEventTypesError: A type is unknown or not open to organizations.
    """
    unique = list(dict.fromkeys(types))
    if any(name not in subscribable_org_event_types() for name in unique):
        raise InvalidEventTypesError(str(_("One or more event types are not valid.")))
    return unique


# Credential keys that are settings, not the target: changing only these raises no owner alert.
_NON_TARGET_KEYS = frozenset({"priority"})


def _target_credentials(credentials: dict[str, t.Any]) -> dict[str, t.Any]:
    """Return the credentials without the keys that do not change where the messages go."""
    return {k: v for k, v in credentials.items() if k not in _NON_TARGET_KEYS}


def _apply_credentials(destination: Destination, credentials: dict[str, t.Any]) -> None:
    """Run ``apply_credentials``; a Pushover that cannot be reached becomes a 503 with a stable code."""
    try:
        apply_credentials(destination, credentials)
    except SafeHTTPError:
        raise CredentialsCheckUnavailableError(
            str(_("The provider could not be reached to check the credentials. Try again later."))
        ) from None


def create_destination(
    organization: Organization,
    *,
    name: str,
    provider: str,
    event_types: list[str],
    credentials: dict[str, t.Any],
) -> Destination:
    """Create an enabled destination for the organization.

    The credentials are checked before the transaction opens, so a slow online check never holds the lock.
    The organization row lock makes the limit count safe against parallel creates.

    Raises:
        InvalidEventTypesError: A type is unknown or not open to organizations.
        InvalidCredentialsError: The credentials are not valid. Nothing is saved.
        DestinationLimitError: The organization has the maximum number of destinations.
        CredentialsCheckUnavailableError: The online Pushover check could not reach Pushover.
    """
    destination = Destination(
        scope=Destination.Scope.ORGANIZATION,
        organization=organization,
        provider=provider,
        name=name,
        event_types=validate_event_types(event_types),
    )
    _apply_credentials(destination, credentials)
    with transaction.atomic():
        Organization.objects.select_for_update().get(pk=organization.pk)
        count = organization.webhook_destinations.filter(scope=Destination.Scope.ORGANIZATION).count()
        if count >= settings.WEBHOOKS_MAX_DESTINATIONS_PER_ORG:
            raise DestinationLimitError(str(_("This organization has reached the maximum number of destinations.")))
        destination.save()
        notify_destination_changed(destination, ACTION_CREATED)
    return destination


def update_destination(
    destination: Destination,
    *,
    name: str | None = None,
    event_types: list[str] | None = None,
    credentials: dict[str, t.Any] | None = None,
    provider: str | None = None,
) -> bool:
    """Update a destination. The provider never changes.

    Submitted credentials are merged over the stored ones. Return True when the credentials (so the target)
    changed after normalisation.

    ``provider`` is the provider the submitted credentials are for, when the caller knows it.

    Raises:
        ProviderMismatchError: The credentials are for another provider. Nothing is saved.
        InvalidEventTypesError: A type is unknown or not open to organizations.
        InvalidCredentialsError: The merged credentials are not valid. Nothing is saved.
        CredentialsCheckUnavailableError: The online Pushover check could not reach Pushover.
        DestinationChangedError: Another update saved new credentials meanwhile. Nothing is saved.
        DisabledByOperatorError: A Revel admin disabled the destination. Nothing is saved.
    """
    if destination.disabled_reason == DISABLED_BY_ADMIN:
        raise _operator_locked()
    if credentials is not None and provider is not None and provider != destination.provider:
        raise ProviderMismatchError(str(_("The credentials are for another provider.")))
    fields = ["updated_at"]
    if name is not None:
        destination.name = name
        fields.append("name")
    if event_types is not None:
        destination.event_types = validate_event_types(event_types)
        fields.append("event_types")
    target_changed = False
    if credentials is not None:
        snapshot = destination.get_credentials()
        # The online Pushover check runs here, outside the row lock.
        _apply_credentials(destination, credentials)
        target_changed = _target_credentials(destination.get_credentials()) != _target_credentials(snapshot)
        fields += ["credentials", "target_hint"]
    with transaction.atomic():
        locked = Destination.objects.select_for_update().only("credentials", "disabled_reason").get(pk=destination.pk)
        if locked.disabled_reason == DISABLED_BY_ADMIN:
            raise _operator_locked()
        if credentials is not None:
            # The merge used the credentials read at request start: refuse if another update saved new ones.
            if locked.get_credentials() != snapshot:
                raise DestinationChangedError(str(_("The destination was changed meanwhile. Reload and try again.")))
        destination.save(update_fields=fields)
        if target_changed:
            notify_destination_changed(destination, ACTION_TARGET_CHANGED)
    return target_changed


def enable_destination(destination: Destination) -> None:
    """Enable a destination for its organization and clear its failure counters and pause.

    Raises:
        DisabledByOperatorError: A Revel admin disabled the destination. Nothing is saved.
    """
    with transaction.atomic():
        lock_enabled_state(destination)
        if destination.disabled_reason == DISABLED_BY_ADMIN:
            raise _operator_locked()
        set_enabled(destination, True)


def disable_destination(destination: Destination) -> None:
    """Disable a destination for its organization. Its open deliveries are skipped.

    A destination a Revel admin disabled keeps that reason, so the organization cannot lift the lock.
    """
    with transaction.atomic():
        lock_enabled_state(destination)
        if destination.disabled_reason == DISABLED_BY_ADMIN:
            return
        set_enabled(destination, False, reason=DISABLED_BY_ORGANIZATION)


def test_destination(destination: Destination) -> TestResult:
    """Send a test notification now, with a total budget of 5 s.

    Raises:
        DisabledByOperatorError: A Revel admin disabled the destination. Nothing is sent.
    """
    if destination.disabled_reason == DISABLED_BY_ADMIN:
        raise _operator_locked()
    return send_test(destination, total_timeout=5.0)


def delete_destination(destination: Destination) -> None:
    """Delete a destination. Its deliveries go with it (cascade) and the history keeps a row."""
    destination.delete()
