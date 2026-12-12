"""Destinations managed by an organization: create, update and delete.

A create and a target change tell the organization owner (see ``org_notifications``).
"""

import datetime
import typing as t
from uuid import UUID

import structlog
from django.conf import settings
from django.db import transaction
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.translation import gettext as _

from accounts.models import RevelUser
from common.safe_http import SafeHTTPError
from events.models import Organization
from webhooks import catalog_org
from webhooks.exceptions import (
    AttendeeNamesTermsError,
    AttendeeNamesUnavailableError,
    CredentialsCheckUnavailableError,
    DestinationChangedError,
    DestinationLimitError,
    DisabledByOperatorError,
    InvalidEventTypesError,
    OwnerReviewRequiredError,
    ProviderMismatchError,
)
from webhooks.models import Destination
from webhooks.owner_review import under_owner_review
from webhooks.providers.generic import new_secret
from webhooks.schema import AttendeeNamesTermsSchema
from webhooks.service.attendee_names import counts_for_notice, restamp_if_notice_starts
from webhooks.service.destinations import (
    DISABLED_BY_ADMIN,
    DISABLED_BY_ORGANIZATION,
    DISABLED_BY_OWNERSHIP_TRANSFER,
    apply_credentials,
    enable_restamping,
    is_hidden,
    lock_enabled_state,
    set_enabled,
)
from webhooks.service.org_notifications import (
    ACTION_CREATED,
    ACTION_SECRET_ROTATED,
    ACTION_TARGET_CHANGED,
    notify_destination_changed,
    notify_destination_disabled,
)
from webhooks.service.test_send import TestResult, send_test

logger = structlog.get_logger(__name__)

SECRET_ROTATION_WINDOW = datetime.timedelta(hours=24)


def _operator_locked() -> DisabledByOperatorError:
    return DisabledByOperatorError(str(_("A Revel admin disabled this destination. Contact Revel support.")))


def _require_generic_enabled(destination: Destination) -> None:
    """Raise Http404 for a generic destination while ``WEBHOOKS_GENERIC_ENABLED`` is off."""
    if destination.provider == Destination.Provider.GENERIC and not settings.WEBHOOKS_GENERIC_ENABLED:
        raise Http404


def subscribable_org_event_types() -> frozenset[str]:
    """Return the event types an organization can subscribe to. ``test.ping`` and the summary are not among them."""
    return frozenset(catalog_org.SUBSCRIBABLE_ORG_TYPES)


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
_NON_TARGET_KEYS = frozenset({"priority", "secret", "previous_secret", "previous_valid_until"})


def _target_credentials(credentials: dict[str, t.Any]) -> dict[str, t.Any]:
    """Return the credentials without the keys that do not change where the messages go."""
    return {k: v for k, v in credentials.items() if k not in _NON_TARGET_KEYS}


# Optional credential keys that an empty string clears on update (#1726). A blank required key keeps its value.
_CLEARABLE_KEYS = frozenset({"thread_id"})


def _apply_credentials(destination: Destination, credentials: dict[str, t.Any], *, clearable: bool = False) -> None:
    """Run ``apply_credentials``; a Pushover that cannot be reached becomes a 503 with a stable code.

    With ``clearable``, an empty string for an optional key (``thread_id``) removes the stored value.
    """
    clear = [key for key in _CLEARABLE_KEYS if credentials.get(key) == ""] if clearable else []
    try:
        apply_credentials(destination, credentials, clear=clear)
    except SafeHTTPError:
        raise CredentialsCheckUnavailableError(
            str(_("The provider could not be reached to check the credentials. Try again later."))
        ) from None


def default_timezone(organization: Organization) -> str:
    """Return the timezone of the organization city, else the server timezone."""
    city = organization.city
    return city.timezone if city is not None and city.timezone else settings.TIME_ZONE


def _check_attendee_names_gate(terms_version: str | None) -> str:
    """Return the accepted terms version, or raise when names cannot be turned on.

    Raises:
        AttendeeNamesUnavailableError: The attendee notice is not live yet.
        AttendeeNamesTermsError: The request does not carry the current terms version.
    """
    if settings.WEBHOOKS_ATTENDEE_NAMES_NOTICE_SINCE is None:
        raise AttendeeNamesUnavailableError(str(_("Attendee names are not available yet.")))
    if terms_version != settings.WEBHOOKS_ATTENDEE_NAMES_TERMS_VERSION:
        raise AttendeeNamesTermsError(str(_("Accept the current attendee names terms to turn attendee names on.")))
    return settings.WEBHOOKS_ATTENDEE_NAMES_TERMS_VERSION


def attendee_names_terms() -> AttendeeNamesTermsSchema:
    """Return the terms version to echo, and whether names can be turned on (the attendee notice is live)."""
    return AttendeeNamesTermsSchema(
        version=settings.WEBHOOKS_ATTENDEE_NAMES_TERMS_VERSION,
        available=settings.WEBHOOKS_ATTENDEE_NAMES_NOTICE_SINCE is not None,
    )


def _turn_attendee_names_on(destination: Destination, terms_version: str | None, actor: RevelUser | None) -> list[str]:
    """Check the gate and stamp the opt-in on the destination. Return the changed field names."""
    version = _check_attendee_names_gate(terms_version)
    destination.include_pii = True
    destination.attendee_names_enabled_at = timezone.now()
    destination.attendee_names_enabled_by = actor
    destination.attendee_names_terms_version = version
    return [
        "include_pii",
        "attendee_names_enabled_at",
        "attendee_names_enabled_by",
        "attendee_names_terms_version",
    ]


def _turn_attendee_names_off(destination: Destination) -> list[str]:
    """Stop sending names. The ``by`` and version stay: the history table keeps the trail."""
    destination.include_pii = False
    destination.attendee_names_enabled_at = None
    return ["include_pii", "attendee_names_enabled_at"]


def _apply_summary_and_names(
    destination: Destination,
    values: dict[str, t.Any],
    *,
    include_attendee_names: bool | None,
    terms_version: str | None,
    actor: RevelUser | None,
) -> list[str]:
    """Set the summary fields that are not None and apply the attendee names change. Return the changed fields.

    Raises:
        AttendeeNamesUnavailableError: Names are turned on and the attendee notice is not live.
        AttendeeNamesTermsError: Names are turned on without the current terms version.
    """
    fields = []
    for field, value in values.items():
        if value is not None:
            setattr(destination, field, value)
            fields.append(field)
    names_on = destination.include_pii and destination.attendee_names_enabled_at is not None
    if include_attendee_names is True and not names_on:
        fields += _turn_attendee_names_on(destination, terms_version, actor)
    elif include_attendee_names is not False and names_on and terms_version is not None:
        # Accept the terms again (after a version bump, names stay paused until this): stamp who and when anew.
        fields += _turn_attendee_names_on(destination, terms_version, actor)
    elif include_attendee_names is False and (destination.include_pii or destination.attendee_names_enabled_at):
        fields += _turn_attendee_names_off(destination)
    return fields


def _apply_changes(
    destination: Destination,
    *,
    name: str | None,
    event_types: list[str] | None,
    values: dict[str, t.Any],
    include_attendee_names: bool | None,
    terms_version: str | None,
    actor: RevelUser | None,
) -> list[str]:
    """Apply an update to a destination whose notice inputs were reloaded under the row lock. Return the fields."""
    fields = ["updated_at"]
    counted_before = counts_for_notice(destination)
    if name is not None:
        destination.name = name
        fields.append("name")
    if event_types is not None:
        destination.event_types = event_types
        fields.append("event_types")
    fields += _apply_summary_and_names(
        destination, values, include_attendee_names=include_attendee_names, terms_version=terms_version, actor=actor
    )
    return fields + restamp_if_notice_starts(destination, counted_before)


def create_destination(
    organization: Organization,
    *,
    name: str,
    provider: str,
    event_types: list[str],
    credentials: dict[str, t.Any],
    actor: RevelUser | None = None,
    summary_cadence: str = Destination.SummaryCadence.OFF,
    summary_hour: int = 8,
    timezone_name: str | None = None,
    send_empty_summary: bool = False,
    include_attendee_names: bool = False,
    accept_attendee_names_terms_version: str | None = None,
) -> Destination:
    """Create an enabled destination for the organization.

    The credentials are checked before the transaction opens, so a slow online check never holds the lock.
    The organization row lock makes the limit count safe against parallel creates.

    Raises:
        InvalidEventTypesError: A type is unknown or not open to organizations.
        AttendeeNamesUnavailableError: Names were asked for and the attendee notice is not live.
        AttendeeNamesTermsError: Names were asked for without the current terms version.
        InvalidCredentialsError: The credentials are not valid. Nothing is saved.
        DestinationLimitError: The organization has the maximum number of destinations.
        CredentialsCheckUnavailableError: The online Pushover check could not reach Pushover.
        Http404: The provider is generic and ``WEBHOOKS_GENERIC_ENABLED`` is off.
    """
    if provider == Destination.Provider.GENERIC and not settings.WEBHOOKS_GENERIC_ENABLED:
        raise Http404
    destination = Destination(
        scope=Destination.Scope.ORGANIZATION,
        organization=organization,
        provider=provider,
        name=name,
        event_types=validate_event_types(event_types),
        summary_cadence=summary_cadence,
        summary_hour=summary_hour,
        timezone=timezone_name or default_timezone(organization),
        send_empty_summary=send_empty_summary,
    )
    if include_attendee_names:
        _check_attendee_names_gate(accept_attendee_names_terms_version)  # Fail before the online credential check.
    if provider == Destination.Provider.GENERIC:
        # The server makes the signing secret. A caller key of that name is stripped in apply_credentials.
        destination.set_credentials({"secret": new_secret()})
    _apply_credentials(destination, credentials)
    with transaction.atomic():
        # The locked row carries the current owner: a transfer that committed meanwhile must get the notice.
        destination.organization = get_object_or_404(Organization.objects.select_for_update(), pk=organization.pk)
        count = organization.webhook_destinations.filter(scope=Destination.Scope.ORGANIZATION).count()
        if count >= settings.WEBHOOKS_MAX_DESTINATIONS_PER_ORG:
            raise DestinationLimitError(str(_("This organization has reached the maximum number of destinations.")))
        if include_attendee_names:  # Stamp last, so the credential check is not inside the window.
            _turn_attendee_names_on(destination, accept_attendee_names_terms_version, actor)
        destination.save()
        notify_destination_changed(destination, ACTION_CREATED)
    return destination


def created_secret(destination: Destination) -> str | None:
    """Return the signing secret of a generic destination, or None for another provider.

    Call it only to build the response of the create request: this is the one time the caller sees the secret.
    """
    if destination.provider != Destination.Provider.GENERIC:
        return None
    return t.cast(str, destination.get_credentials()["secret"])


def update_destination(
    destination: Destination,
    *,
    name: str | None = None,
    event_types: list[str] | None = None,
    credentials: dict[str, t.Any] | None = None,
    provider: str | None = None,
    actor: RevelUser | None = None,
    summary_cadence: str | None = None,
    summary_hour: int | None = None,
    timezone_name: str | None = None,
    send_empty_summary: bool | None = None,
    include_attendee_names: bool | None = None,
    accept_attendee_names_terms_version: str | None = None,
) -> bool:
    """Update a destination. The provider never changes.

    Submitted credentials are merged over the stored ones. Return True when the credentials (so the target)
    changed after normalisation.

    None leaves a field unchanged. An empty string clears an optional field (#1726): ``timezone_name`` goes back to
    ``default_timezone`` and a Discord ``thread_id`` is removed.

    ``provider`` is the provider the submitted credentials are for, when the caller knows it.

    Raises:
        ProviderMismatchError: The credentials are for another provider. Nothing is saved.
        InvalidEventTypesError: A type is unknown or not open to organizations.
        AttendeeNamesUnavailableError: Names are turned on and the attendee notice is not live. Nothing is saved.
        AttendeeNamesTermsError: Names are turned on without the current terms version. Nothing is saved.
        InvalidCredentialsError: The merged credentials are not valid. Nothing is saved.
        CredentialsCheckUnavailableError: The online Pushover check could not reach Pushover.
        DestinationChangedError: Another update saved new credentials meanwhile. Nothing is saved.
        DisabledByOperatorError: A Revel admin disabled the destination. Nothing is saved.
        OwnerReviewRequiredError: An ownership transfer holds it for review and ``actor`` is not the owner.
            Nothing is saved.
        Http404: The destination is generic and ``WEBHOOKS_GENERIC_ENABLED`` is off, or it was deleted meanwhile.
    """
    _require_generic_enabled(destination)
    if destination.disabled_reason == DISABLED_BY_ADMIN:
        raise _operator_locked()
    _require_owner_review(destination, actor)  # First: before validation and the online credential check.
    if credentials is not None and provider is not None and provider != destination.provider:
        raise ProviderMismatchError(str(_("The credentials are for another provider.")))
    new_event_types = validate_event_types(event_types) if event_types is not None else None
    target_changed = False
    if credentials is not None:
        snapshot = destination.get_credentials()
        # The online Pushover check runs here, outside the row lock.
        _apply_credentials(destination, credentials, clearable=True)
        target_changed = _target_credentials(destination.get_credentials()) != _target_credentials(snapshot)
    with transaction.atomic():
        locked = lock_enabled_state(destination)
        if locked.disabled_reason == DISABLED_BY_ADMIN:
            raise _operator_locked()
        _require_owner_review(destination, actor)  # On the locked row: a transfer may have started meanwhile.
        if credentials is not None:
            # The merge used the credentials read at request start: refuse if another update saved new ones.
            if locked.get_credentials() != snapshot:
                raise DestinationChangedError(str(_("The destination was changed meanwhile. Reload and try again.")))
        # The notice inputs were reloaded under the row lock, so counted_before and the stamp are not stale.
        fields = _apply_changes(
            destination,
            name=name,
            event_types=new_event_types,
            values={
                "summary_cadence": summary_cadence,
                "summary_hour": summary_hour,
                "timezone": (
                    default_timezone(t.cast(Organization, destination.organization))
                    if timezone_name == ""
                    else timezone_name
                ),
                "send_empty_summary": send_empty_summary,
            },
            include_attendee_names=include_attendee_names,
            terms_version=accept_attendee_names_terms_version,
            actor=actor,
        )
        if credentials is not None:
            fields += ["credentials", "target_hint"]
        destination.save(update_fields=fields)
        if target_changed:
            notify_destination_changed(destination, ACTION_TARGET_CHANGED)
    return target_changed


def rotate_secret(destination: Destination, actor: RevelUser | None) -> str:
    """Make a new signing secret for a generic destination. Return it: the caller shows it once.

    The old secret keeps signing next to the new one for 24 hours. A second rotation inside that window drops the
    oldest secret at once. The credentials are read from the locked row, so a parallel credential update cannot
    bring the old secret back.

    Raises:
        ProviderMismatchError: The destination is not a generic one.
        DisabledByOperatorError: A Revel admin disabled the destination. Nothing is saved.
        OwnerReviewRequiredError: An ownership transfer holds it for review and ``actor`` is not the owner.
        Http404: The destination is generic and ``WEBHOOKS_GENERIC_ENABLED`` is off, or it was deleted meanwhile.
    """
    _require_generic_enabled(destination)
    if destination.provider != Destination.Provider.GENERIC:
        raise ProviderMismatchError(str(_("The credentials are for another provider.")))
    with transaction.atomic():
        locked = lock_enabled_state(destination)
        if locked.disabled_reason == DISABLED_BY_ADMIN:
            raise _operator_locked()
        _require_owner_review(destination, actor)
        credentials = locked.get_credentials()
        secret = new_secret()
        credentials["previous_secret"] = credentials["secret"]
        credentials["previous_valid_until"] = (timezone.now() + SECRET_ROTATION_WINDOW).isoformat()
        credentials["secret"] = secret
        destination.set_credentials(credentials)
        destination._change_reason = "secret rotated"  # type: ignore[attr-defined]  # simple_history reads it.
        destination.save(update_fields=["credentials", "updated_at"])
        notify_destination_changed(destination, ACTION_SECRET_ROTATED)
    logger.info(
        "webhooks_secret_rotated", destination_id=str(destination.pk), actor_id=str(actor.pk) if actor else None
    )
    return secret


def _require_owner_review(destination: Destination, actor: RevelUser | None) -> None:
    """Refuse anyone but the current owner while an ownership transfer holds the destination for review.

    Raises:
        OwnerReviewRequiredError: The review marker is set and ``actor`` is not the owner.
        Http404: The organization was deleted meanwhile (#1701).
    """
    if not under_owner_review(destination):
        return
    owner_id = get_object_or_404(
        Organization.objects.only("owner_id"), pk=t.cast(UUID, destination.organization_id)
    ).owner_id
    if actor is None or actor.pk != owner_id:
        raise OwnerReviewRequiredError(
            str(_("The organization owner must review this destination and enable it after the transfer."))
        )


def enable_destination(destination: Destination, actor: RevelUser | None = None) -> None:
    """Enable a destination for its organization and clear its failure counters and pause.

    After an ownership transfer only the current owner may enable it (the marker is checked on the locked row).
    Once enabled, the reason and the marker are cleared and the usual staff rules apply again.

    Raises:
        DisabledByOperatorError: A Revel admin disabled the destination. Nothing is saved.
        OwnerReviewRequiredError: An ownership transfer disabled it and ``actor`` is not the owner. Nothing is saved.
        Http404: The destination is generic and ``WEBHOOKS_GENERIC_ENABLED`` is off, or it was deleted meanwhile.
    """
    _require_generic_enabled(destination)
    with transaction.atomic():
        lock_enabled_state(destination)
        if destination.disabled_reason == DISABLED_BY_ADMIN:
            raise _operator_locked()
        _require_owner_review(destination, actor)
        enable_restamping(destination)


def disable_destination(destination: Destination) -> None:
    """Disable a destination for its organization. Its open deliveries are skipped.

    A destination a Revel admin disabled, or one waiting for the owner's review after a transfer, keeps that reason,
    so the organization cannot lift the lock by disabling first.

    Raises:
        Http404: The destination was deleted meanwhile.
    """
    with transaction.atomic():
        lock_enabled_state(destination)
        if destination.disabled_reason == DISABLED_BY_ADMIN or under_owner_review(destination):
            return
        set_enabled(destination, False, reason=DISABLED_BY_ORGANIZATION)


def test_destination(destination: Destination, actor: RevelUser | None = None) -> TestResult:
    """Send a test notification now, with a total budget of 5 s.

    Raises:
        DisabledByOperatorError: A Revel admin disabled the destination. Nothing is sent.
        OwnerReviewRequiredError: An ownership transfer holds it for review and ``actor`` is not the owner.
        Http404: The destination is generic and ``WEBHOOKS_GENERIC_ENABLED`` is off, or it was deleted meanwhile.
    """
    _require_generic_enabled(destination)
    # Read the committed state without a row lock: under ATOMIC_REQUESTS a lock would last through the send.
    state = (
        Destination.objects.filter(pk=destination.pk)
        .values_list("enabled", "disabled_reason", "owner_review_required")
        .first()
    )
    if state is None:  # Deleted meanwhile.
        raise Http404
    destination.enabled, destination.disabled_reason, destination.owner_review_required = state
    if destination.disabled_reason == DISABLED_BY_ADMIN:
        raise _operator_locked()
    _require_owner_review(destination, actor)  # Nothing goes to a target the new owner has not reviewed.
    return send_test(destination, total_timeout=5.0)


def delete_destination(destination: Destination) -> None:
    """Delete a destination. Its deliveries go with it (cascade) and the history keeps a row.

    The destination row is locked first. Every disable and transfer locks the destination, then updates its
    deliveries. The cascade deletes deliveries first, so without this lock the opposite order could deadlock.

    Raises:
        Http404: The destination was deleted meanwhile.
    """
    with transaction.atomic():
        lock_enabled_state(destination)
        destination.delete()


def disable_for_ownership_transfer(organization: Organization) -> int:
    """Put every organization destination under the review of the new owner. Return the count disabled.

    Call it inside the transaction that saves the new owner. All destinations of the organization are locked in one
    query, in primary-key order, so a concurrent enable or disable waits for the transfer. A concurrent
    ``delete_destination`` locks the row first, so it also finishes first or waits (same lock order).
    Every destination gets the review marker, so only the owner can enable it (``enable_destination``), and a Revel
    admin who lifts a lock does not enable it (``enable_by_admin``). An enabled destination is disabled, and the new
    owner gets one notice for each. A destination that was already disabled keeps its reason (an admin lock, a
    gone or failing reason) and gets no notice. A generic destination that is hidden (``WEBHOOKS_GENERIC_ENABLED``
    off) is disabled without a notice: the owner cannot see it yet. This never enables a destination.
    """
    locked = (
        Destination.objects.select_for_update(no_key=True)
        .filter(scope=Destination.Scope.ORGANIZATION, organization=organization)
        .order_by("pk")
    )
    disabled = 0
    for destination in locked:
        if destination.owner_review_required and not destination.enabled:
            continue
        destination.owner_review_required = True
        if not destination.enabled:  # Keep its reason. Only the marker is new.
            destination.save(update_fields=["owner_review_required", "updated_at"])
            continue
        set_enabled(destination, False, reason=DISABLED_BY_OWNERSHIP_TRANSFER)  # Saves the marker in the same row.
        disabled += 1
        if is_hidden(destination):
            continue
        destination.organization = organization  # Saves a query for the notice context; send() reads the owner.
        notify_destination_disabled(destination, DISABLED_BY_OWNERSHIP_TRANSFER)
    logger.info("webhooks_disabled_for_ownership_transfer", disabled=disabled)
    return disabled
