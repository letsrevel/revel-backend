"""Service layer for discount code validation and application."""

import typing as t
from collections import Counter
from decimal import Decimal
from uuid import UUID

import structlog
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Exists, F, OuterRef, Q, QuerySet, Value
from django.db.models.functions import Greatest
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from ninja.errors import HttpError

from accounts.models import RevelUser
from events.exceptions import DuplicateDiscountCodeError
from events.models import Event, EventSeries, Organization, Payment, Ticket, TicketTier
from events.models.discount_code import DiscountCode
from events.utils.coverage_lock import lock_rows_key_share
from events.utils.tier_pricing import online_quote_floor

if t.TYPE_CHECKING:
    from django.contrib.auth.models import AnonymousUser

    from events import schema
    from events.schema.discount_code import DiscountCodeCreateSchema, DiscountCodeUpdateSchema
    from events.service.batch_ticket_service.context import CartGroup

logger = structlog.get_logger(__name__)

# Mapping from schema field name → (model M2M attr name, related model class)
_M2M_FIELDS: dict[str, tuple[str, type[Event] | type[EventSeries] | type[TicketTier]]] = {
    "series_ids": ("series", EventSeries),
    "event_ids": ("events", Event),
    "tier_ids": ("tiers", TicketTier),
}


def _lock_scope_targets(organization_id: UUID, m2m_data: dict[str, list[UUID]]) -> None:
    """Lock the scope targets that a create or an edit links, before the code row (#1830).

    Lock order: TicketTier -> EventSeries -> Event -> DiscountCode, each in pk order, as in the deletes that remove
    a target. A delete in flight makes this call wait, and the target is then gone. Or the delete waits for the edit.
    The series lock is ``FOR NO KEY UPDATE``, the mode of the deletes: they do not hold a series ``FOR UPDATE``, so
    ``KEY SHARE`` would not wait, and the edit and the delete could then each wait for the other's code or series.

    Args:
        organization_id: The organization of the code. Tiers belong to it through their event.
        m2m_data: The scope lists that the write sends, by schema field name.

    Raises:
        HttpError: 400 if an id does not exist or belongs to another organization; 409 if a target is deleted
            at the same time.
    """
    tiers, series, events = (set(m2m_data.get(key, ())) for key in ("tier_ids", "series_ids", "event_ids"))
    if (
        TicketTier.objects.filter(id__in=tiers, event__organization_id=organization_id).count() != len(tiers)
        or EventSeries.objects.filter(id__in=series, organization_id=organization_id).count() != len(series)
        or Event.objects.filter(id__in=events, organization_id=organization_id).count() != len(events)
    ):
        raise HttpError(
            400, str(_("One or more referenced objects are invalid or do not belong to this organization."))
        )
    locked_series = EventSeries.objects.select_for_update(no_key=True, of=("self",)).filter(pk__in=series)
    if (
        lock_rows_key_share(TicketTier, tiers) != tiers
        or set(locked_series.order_by("pk").values_list("pk", flat=True)) != series
        or lock_rows_key_share(Event, events) != events
    ):
        raise HttpError(409, str(_("Another change to the same item happened at the same time. Please try again.")))


def _set_m2m_relations(dc: DiscountCode, m2m_data: dict[str, list[UUID]]) -> None:
    """Set the scope links of a discount code. ``_lock_scope_targets`` has checked and locked the targets."""
    for schema_field, ids in m2m_data.items():
        attr_name, _model_cls = _M2M_FIELDS[schema_field]
        getattr(dc, attr_name).set(ids)


def _tier_currency(organization: Organization, tier_ids: list[UUID], requested: str | None) -> str:
    """Resolve a tier-scoped fixed-amount code's currency from its tiers (#997).

    A fixed discount can only ever apply to tiers priced in its own currency, so a
    tier-scoped code takes its tiers' currency rather than asking the organizer for it.

    Raises:
        HttpError: If the tiers are unknown, span several currencies, or disagree with
            an explicitly requested currency.
    """
    currencies = set(
        TicketTier.objects.filter(id__in=tier_ids, event__organization=organization).values_list("currency", flat=True)
    )
    if not currencies:
        raise HttpError(
            400, str(_("One or more referenced objects are invalid or do not belong to this organization."))
        )
    if len(currencies) > 1:
        raise HttpError(400, str(_("All tiers of a fixed amount discount code must use the same currency.")))
    (tier_currency,) = currencies
    if requested and requested != tier_currency:
        raise HttpError(400, str(_("The discount code currency must match the currency of its tiers.")))
    return tier_currency


def set_scope_required(dc: DiscountCode, value: bool | None) -> None:
    """Write ``scope_required`` when ``value`` is not None (#1812).

    The value comes from the edit's intent (``scope_required_after_edit`` or the admin form), never from a re-read
    of the links: a concurrent delete can cascade the links away before such a re-read.

    Args:
        dc: The discount code. Its ``scope_required`` attribute is updated to match.
        value: The new flag. None keeps the current flag.
    """
    if value is None:
        return
    # Compare with the row, not with ``dc``: the admin passes an instance read before the save.
    DiscountCode.objects.filter(pk=dc.pk).exclude(scope_required=value).update(scope_required=value)
    dc.scope_required = value


def scope_required_after_edit(dc: DiscountCode, m2m_data: dict[str, list[UUID]]) -> bool | None:
    """The ``scope_required`` value that an explicit scope edit gives, from the edit's intent (#1812, #1826).

    - The scope after the edit (the sent lists, and the current links of the relations not sent) is not empty: True.
    - The edit clears links that existed: False. The code is org-wide again.
    - Nothing to clear (all empty before and after): None, the flag stays. A code that a delete left valid nowhere
      stays valid nowhere when an edit sends empty lists, for example when the edit form turns it on again.

    Call it before the M2M write, under the code lock. A cascade that commits before the read leaves nothing to
    clear, so the flag stays.

    Args:
        dc: The discount code, locked by the caller.
        m2m_data: The scope lists that the edit sends, by schema field name.

    Returns:
        The new flag, or None to keep it.
    """
    before = {key: getattr(dc, attr).exists() for key, (attr, _model) in _M2M_FIELDS.items()}
    after = {key: bool(m2m_data[key]) if key in m2m_data else before[key] for key in _M2M_FIELDS}
    if any(after.values()):
        return True
    if any(before.values()):
        return False
    return None


@transaction.atomic
def create_discount_code(
    organization: Organization,
    payload: "DiscountCodeCreateSchema",
) -> DiscountCode:
    """Create a discount code with optional M2M scope relations.

    Args:
        organization: The owning organization.
        payload: Validated create schema.

    Returns:
        The created DiscountCode instance.

    Raises:
        DuplicateDiscountCodeError: If a discount code with the same ``code`` already
            exists for the organization.
    """
    data = payload.model_dump()
    data["code"] = data["code"].upper()
    # Always pop M2M keys (they aren't model fields); keep only truthy values for .set()
    m2m_data = {key: val for key in _M2M_FIELDS if (val := data.pop(key, None))}
    data["scope_required"] = bool(m2m_data)  # a code made with a scope is never org-wide (#1812)
    _lock_scope_targets(organization.pk, m2m_data)
    if data["discount_type"] == DiscountCode.DiscountType.FIXED_AMOUNT and "tier_ids" in m2m_data:
        data["currency"] = _tier_currency(organization, m2m_data["tier_ids"], data["currency"])
    # Reject duplicates race-safely (see #520). TimeStampedModel.save() runs full_clean(),
    # so a sequential duplicate is caught by validate_constraints() and raised as a
    # ValidationError (its SELECT sees the existing row), while a genuine concurrent race
    # slips past full_clean and raises IntegrityError at INSERT. The nested savepoint
    # isolates the failed INSERT (which would otherwise poison this outer @transaction.atomic);
    # we then confirm the (organization, code) collision before mapping to a clear 409, and
    # re-raise any unrelated validation error untouched. (get_or_create_with_race_protection
    # can't be used here: it re-queries after the IntegrityError without its own savepoint.)
    try:
        with transaction.atomic():
            dc = DiscountCode.objects.create(organization=organization, **data)
    except IntegrityError, ValidationError:
        if DiscountCode.objects.filter(organization=organization, code=data["code"]).exists():
            raise DuplicateDiscountCodeError
        raise
    _set_m2m_relations(dc, m2m_data)
    return dc


@transaction.atomic
def update_discount_code(
    dc: DiscountCode,
    payload: "DiscountCodeUpdateSchema",
) -> DiscountCode:
    """Update a discount code's scalar fields and M2M scope relations.

    Args:
        dc: The existing DiscountCode instance.
        payload: Validated update schema (exclude_unset semantics).

    Returns:
        The refreshed DiscountCode instance with prefetched M2M.

    Raises:
        Http404: The code was deleted meanwhile.
        HttpError: 400 or 409 for a scope target, see ``_lock_scope_targets``.
    """
    from events.service import update_db_instance

    data = payload.model_dump(exclude_unset=True)
    # Pop M2M keys; treat explicit null as "clear relation"
    m2m_data = {key: (data.pop(key) or []) for key in _M2M_FIELDS if key in data}

    # The targets first, then the code, as in the deletes. Under the code lock, two scope edits run one after the
    # other: each .set() computes its diff from committed links, so the result is never a union of both (#1830).
    _lock_scope_targets(dc.organization_id, m2m_data)
    dc = get_object_or_404(DiscountCode.objects.select_for_update(), pk=dc.pk)

    # Re-derive a tier-scoped fixed code's currency whenever its type, currency or tiers change
    discount_type = data.get("discount_type", dc.discount_type)
    touched = {"discount_type", "currency", "tier_ids"} & (data.keys() | m2m_data.keys())
    if discount_type == DiscountCode.DiscountType.FIXED_AMOUNT and touched:
        tier_ids = m2m_data["tier_ids"] if "tier_ids" in m2m_data else list(dc.tiers.values_list("id", flat=True))
        if tier_ids:
            data["currency"] = _tier_currency(dc.organization, tier_ids, data.get("currency"))

    if data:
        dc = update_db_instance(dc, **data)

    scope_required = scope_required_after_edit(dc, m2m_data) if m2m_data else None
    _set_m2m_relations(dc, m2m_data)
    set_scope_required(dc, scope_required)

    return DiscountCode.objects.prefetch_related("series", "events", "tiers").get(pk=dc.pk)


@transaction.atomic
def delete_discount_code(dc: DiscountCode) -> t.Literal["deleted", "deactivated"]:
    """Delete a discount code, hard-deleting it only when it was never used.

    A code is considered unused when its ``times_used`` counter is zero *and* no
    ticket references it at all (any status). ``times_used`` only decrements when an
    unfinished checkout (a still-PENDING ticket) is removed or cancelled, see
    :func:`release_discount_uses`; a confirmed ticket keeps its use. The two checks
    are belt-and-suspenders: either one being non-empty means the code has
    redemption history worth keeping. Unused codes are hard-deleted,
    which also frees the ``(organization, code)`` slot for reuse. Used codes are
    deactivated (``is_active = False``) to preserve the redemption history on
    their tickets.

    The row is re-fetched under ``select_for_update`` (mirroring ``apply_discount``)
    so a concurrent purchase can't slip a ticket past the check and then have its
    ``Ticket.discount_code`` FK silently nulled by the hard delete (``SET_NULL``).

    Args:
        dc: The discount code to delete.

    Returns:
        ``"deleted"`` if the row was hard-deleted, ``"deactivated"`` otherwise.
    """
    dc = get_object_or_404(DiscountCode.objects.select_for_update(), pk=dc.pk)
    if dc.times_used == 0 and not dc.tickets.exists():
        dc.delete()
        return "deleted"
    dc.is_active = False
    dc.save(update_fields=["is_active"])
    return "deactivated"


def codes_scoped_to(
    *,
    events: QuerySet[Event] | None = None,
    series: QuerySet[EventSeries] | None = None,
    tiers: QuerySet[TicketTier] | None = None,
) -> QuerySet[DiscountCode]:
    """The discount codes, active or not, with a scope link to one of ``events``, ``series`` or ``tiers`` (#1812).

    Inactive codes are included so that the delete also locks them: a code reactivated during the delete waits.

    Args:
        events: The events that a delete removes.
        series: The series that a delete removes.
        tiers: The ticket tiers that a delete removes.

    Returns:
        The codes linked to at least one of the targets. Empty when no target set is given.
    """
    link = Q()
    if events is not None:
        link |= Q(events__in=events)
    if series is not None:
        link |= Q(series__in=series)
    if tiers is not None:
        link |= Q(tiers__in=tiers)
    if not link:
        return DiscountCode.objects.none()
    return DiscountCode.objects.filter(pk__in=DiscountCode.objects.filter(link).values("pk"))


def deactivate_codes_orphaned_by_delete(
    code_ids: t.Collection[UUID],
    *,
    events: QuerySet[Event] | None = None,
    series: QuerySet[EventSeries] | None = None,
    tiers: QuerySet[TicketTier] | None = None,
) -> int:
    """Deactivate the active codes of ``code_ids`` whose only scope targets are about to be deleted (#1812).

    A code that has or had a scope is never org-wide: an empty scope on such a code is valid nowhere
    (``scope_required``). This function marks every code of ``code_ids`` as ``scope_required``. That covers
    codes made by the previous release in a rolling deploy, which kept the default False.

    The delete deactivates a code whose only targets it removes, so the organizer sees it as inactive.
    A link that commits during the delete (a series is locked only FOR NO KEY UPDATE) goes with the cascade.
    The code keeps ``scope_required=True``, so it is valid nowhere, not org-wide.

    ``code_ids`` are the codes that ``lock_for_cascade_delete(codes=codes_scoped_to(...))`` returned. It locked
    them in its one pk-ordered DiscountCode pass, with the codes whose uses it gives back.

    Call it after the guards and before the delete, with querysets evaluated against the pre-delete rows.

    Args:
        code_ids: The codes locked by ``lock_for_cascade_delete``.
        events: The events that the delete removes.
        series: The series that the delete removes.
        tiers: The ticket tiers that the delete removes.

    Returns:
        The number of codes deactivated.
    """
    DiscountCode.objects.filter(pk__in=code_ids, scope_required=False).update(scope_required=True)
    orphaned = DiscountCode.objects.filter(pk__in=code_ids, is_active=True)
    for field, target, deleted in (
        ("events", "event", events),
        ("series", "eventseries", series),
        ("tiers", "tickettier", tiers),
    ):
        # A link to a target that stays: the code is not orphaned.
        remaining = getattr(DiscountCode, field).through.objects.filter(discountcode_id=OuterRef("pk"))
        if deleted is not None:
            remaining = remaining.exclude(**{f"{target}__in": deleted})
        orphaned = orphaned.exclude(Exists(remaining))
    return orphaned.update(is_active=False, updated_at=timezone.now())


def _check_scope_applicability(dc: DiscountCode, tier: TicketTier) -> None:
    """Check if the discount code applies to the given tier (union logic).

    Raises:
        HttpError: If the discount code is not applicable to this tier.
    """
    has_scope = dc.tiers.exists() or dc.events.exists() or dc.series.exists()
    if not has_scope:
        if dc.scope_required:
            # The code had a scope that a delete removed: valid nowhere, never org-wide.
            raise HttpError(400, str(_("This discount code is not valid for this ticket tier.")))
        return  # No scope narrowing = org-wide

    tier_match = dc.tiers.filter(pk=tier.pk).exists()
    event_match = dc.events.filter(pk=tier.event_id).exists()
    series_match = tier.event.event_series_id is not None and dc.series.filter(pk=tier.event.event_series_id).exists()
    if not (tier_match or event_match or series_match):
        raise HttpError(400, str(_("This discount code is not valid for this ticket tier.")))


def _validate_core(
    code: str,
    organization: Organization,
    tier: TicketTier,
) -> DiscountCode:
    """Core validation shared by authenticated and anonymous flows.

    Checks: lookup, dates, global usage limit (optimistic), tier type,
    scope applicability and currency match. ``min_purchase_amount`` is **not**
    checked here — see :func:`assert_min_purchase_amount`.

    Args:
        code: The discount code string.
        organization: The organization owning the event.
        tier: The ticket tier being purchased.

    Returns:
        The validated DiscountCode instance.

    Raises:
        HttpError: If the discount code is invalid or not applicable.
    """
    now = timezone.now()

    try:
        dc = DiscountCode.objects.get(code=code.upper(), organization=organization, is_active=True)
    except DiscountCode.DoesNotExist:
        raise HttpError(400, str(_("Invalid discount code.")))

    # Date validity
    if dc.valid_from and dc.valid_from > now:
        raise HttpError(400, str(_("This discount code is not yet active.")))
    if dc.valid_until and dc.valid_until < now:
        raise HttpError(400, str(_("This discount code has expired.")))

    # Global usage limit (optimistic — definitive check under lock in apply_discount)
    if dc.max_uses is not None and dc.times_used >= dc.max_uses:
        raise HttpError(400, str(_("This discount code has reached its usage limit.")))

    # Tier type checks
    if tier.payment_method == TicketTier.PaymentMethod.FREE:
        raise HttpError(400, str(_("Discount codes cannot be applied to free tickets.")))
    if tier.price_type == TicketTier.PriceType.PWYC:
        raise HttpError(400, str(_("Discount codes cannot be applied to pay-what-you-can tickets.")))

    _check_scope_applicability(dc, tier)

    # Currency match for FIXED_AMOUNT
    if dc.discount_type == DiscountCode.DiscountType.FIXED_AMOUNT and dc.currency != tier.currency:
        raise HttpError(400, str(_("This discount code is not valid for this currency.")))

    return dc


def assert_min_purchase_amount(discount_code: DiscountCode, total_amount: Decimal) -> None:
    """Enforce ``min_purchase_amount`` against a cart's real pre-discount total (spec §5.6).

    Deferred out of :func:`_validate_core` deliberately. That runs before seats are
    resolved, so the only total it could compute was ``tier.price * batch_size`` —
    which is simply the wrong number on a category-priced tier, and which
    :func:`validate_discount_code_anonymous` computed with a hardcoded
    ``batch_size=1``. Checkout knows the real total and calls this under the tier lock.
    A "conservative" pre-check off the cheapest category was considered and struck: it
    *underestimates* the total, so it would falsely reject valid carts.

    Args:
        discount_code: The validated discount code.
        total_amount: The cart's pre-discount total (sum of the resolved seat prices).

    Raises:
        HttpError: 400, if the cart is below the code's minimum.
    """
    if total_amount < discount_code.min_purchase_amount:
        raise HttpError(
            400,
            str(_("Minimum purchase amount of {amount} required to use this discount code.")).format(
                amount=discount_code.min_purchase_amount,
            ),
        )


def _check_per_user_usage(dc: DiscountCode, user: RevelUser, batch_size: int, *, count_held: bool = True) -> None:
    """Optimistic per-user usage limit check.

    With ``count_held=False`` the user's earlier uses do not count: only the purchase on its own is checked.

    Raises:
        HttpError: If per-user usage limit would be exceeded.
    """
    user_usage = 0
    if count_held:
        user_usage = (
            Ticket.objects.filter(
                discount_code=dc,
                user=user,
            )
            .exclude(status=Ticket.TicketStatus.CANCELLED)
            .count()
        )
    if user_usage + batch_size > dc.max_uses_per_user:
        raise HttpError(400, str(_("You have already used this discount code the maximum number of times.")))


def validate_discount_code(
    code: str,
    organization: Organization,
    tier: TicketTier,
    user: RevelUser,
    batch_size: int,
    *,
    count_held: bool = True,
) -> DiscountCode:
    """Validate a discount code for a specific purchase.

    Performs optimistic checks (dates, limits, scope, etc.). The definitive
    usage-limit check happens under lock in apply_discount().

    Args:
        code: The discount code string.
        organization: The organization owning the event.
        tier: The ticket tier being purchased.
        user: The purchasing user.
        batch_size: Number of tickets in the purchase.
        count_held: Whether the user's earlier uses of the code count toward the per-user limit.

    Returns:
        The validated DiscountCode instance.

    Raises:
        HttpError: If the discount code is invalid or not applicable.
    """
    dc = _validate_core(code, organization, tier)

    # Per-user usage limit (optimistic — definitive check under lock in apply_discount)
    _check_per_user_usage(dc, user, batch_size, count_held=count_held)

    logger.info(
        "discount_code_validated",
        code=dc.code,
        user_id=str(user.id),
        tier_id=str(tier.id),
        discount_type=dc.discount_type,
        discount_value=str(dc.discount_value),
    )

    return dc


def validate_discount_code_anonymous(
    code: str,
    organization: Organization,
    tier: TicketTier,
) -> DiscountCode:
    """Validate a discount code for anonymous (guest) users.

    Skips per-user limit checks since there is no authenticated user.

    Args:
        code: The discount code string.
        organization: The organization owning the event.
        tier: The ticket tier being purchased.

    Returns:
        The validated DiscountCode instance.

    Raises:
        HttpError: If the discount code is invalid or not applicable.
    """
    return _validate_core(code, organization, tier)


def _no_qualifying_group_error(errors: list[HttpError]) -> HttpError:
    """Pick the error to raise when a cart code qualified for no group at all (#846).

    A single generic "does not apply to any tier" message hid the real reason
    (expired, usage limit reached, wrong currency...) that a one-group cart
    surfaces verbatim. So:

    * one group checked → re-raise ITS error (byte-identical to the legacy path);
    * several groups, all rejected for the SAME reason (identical messages, e.g. an
      expired code, which fails the same way everywhere) → re-raise that error, it
      is both more specific and unambiguous;
    * several groups rejected for DIFFERENT reasons → the generic cart message, since
      no single per-group reason describes the cart.

    Args:
        errors: The per-group rejections, in cart order (never empty in practice:
            a cart has at least one group and no group qualified).

    Returns:
        The ``HttpError`` the caller should raise.
    """
    messages = {str(exc) for exc in errors}
    if errors and len(messages) == 1:
        return errors[0]
    return HttpError(400, str(_("This discount code does not apply to any tier in your cart.")))


def validate_cart_discount(
    code: str,
    event: Event,
    groups: "t.Sequence[CartGroup]",
    user: RevelUser,
    *,
    count_held: bool = True,
) -> tuple[DiscountCode, set[UUID]]:
    """Validate a discount code against every tier in a multi-tier cart (#846).

    A cart code need not apply to every group: the per-group pass runs
    :func:`_validate_core` — **applicability only** (scope, a free/PWYC tier, currency
    mismatch, plus the code-level active/window/global-limit checks, which fail
    identically on every group) — and simply drops the groups it rejects rather than
    failing the whole cart. Only when NO group qualifies is the cart itself rejected —
    and then the specific per-group reason is surfaced whenever it is unambiguous
    (see :func:`_no_qualifying_group_error`) instead of collapsing to one generic message.

    The **per-user usage limit is deliberately not a per-group check**: it is a property
    of the buyer and the whole cart, not of one tier's applicability. Running it per group
    made a group larger than the buyer's remaining allowance drop out silently — a
    3+1 cart under ``max_uses_per_user=2`` quietly discounted 1 ticket of 4, while the
    same 2+2 cart correctly 400'd. So it runs
    exactly once, in the definitive validation call below: :func:`validate_discount_code`
    reruns with the SUMMED ticket count across every applicable group, so the usage limits
    see the cart's true consumption instead of one group's slice of it, and an over-limit
    cart fails as a cart.

    Args:
        code: The discount code string.
        event: The event being checked out.
        groups: The cart's groups (one per tier, tier objects attached). Domain
            objects, not the wire schema: the deprecated guest routes accept carts
            wider than ``CheckoutGroupSchema``'s buyer-input bounds, and this
            helper only ever reads the tier and the ticket count.
        user: The purchasing user.
        count_held: Whether the user's earlier uses of the code count toward the per-user limit.
            False checks the cart on its own.

    Returns:
        The validated ``DiscountCode`` and the set of tier ids it applies to.

    Raises:
        HttpError: If the code applies to none of the cart's tiers — the single
            per-group rejection when every group failed for the same reason,
            otherwise 400 with the generic cart message — or if the cart's summed
            ticket count exceeds a usage limit.
    """
    valid_tier_ids: set[UUID] = set()
    applicable_count = 0
    representative_tier: TicketTier | None = None
    errors: list[HttpError] = []
    for group in groups:
        tier = group.tier
        try:
            _validate_core(code, event.organization, tier)
        except HttpError as exc:
            errors.append(exc)
            continue
        valid_tier_ids.add(tier.id)
        # A group tier (#1770) uses the code once per group: apply_discount counts the tickets that carry it.
        applicable_count += max(1, len(group.items) // tier.people_per_ticket)
        representative_tier = representative_tier or tier

    if representative_tier is None:
        raise _no_qualifying_group_error(errors)

    # Any already-qualified tier stands in for the (redundant) scope/currency re-check;
    # what this call is here for is the per-user usage limit — checked once, against the
    # cart's real total rather than any single group's slice of it.
    dc = validate_discount_code(
        code, event.organization, representative_tier, user, applicable_count, count_held=count_held
    )
    return dc, valid_tier_ids


def preview_discount_code(
    code: str,
    organization: Organization,
    tier: TicketTier,
    user: "RevelUser | AnonymousUser",
) -> "schema.DiscountCodeValidationResponse":
    """Validate a discount code and return a preview of the discounted price.

    Handles both authenticated and anonymous users. Does not decrement usage.

    ``discounted_price`` is omitted on a **category-priced** tier. There is no single
    such price there: each seat discounts off its own category price, and ``tier.price``
    is not what any painted seat costs — quoting it would hand the buyer a number
    checkout will not honour (a 10% code on an 80.00 Premium seat is 72.00, not 4.50 off
    a leftover flat 5.00). This endpoint deliberately does **not** grow a second price
    computation to fix that: :func:`~events.service.seating.pricing.resolve_seat_price`
    is the single price authority, and the seat-aware VAT preview
    (``POST /events/{id}/vat-preview``) is the endpoint that already reaches it with the
    buyer's actual seats or zone. What this endpoint exists to answer — is the code
    valid, and what kind/size of discount is it — still comes back in full.

    Args:
        code: The discount code string.
        organization: The organization owning the event.
        tier: The ticket tier.
        user: The user (may be anonymous).

    Returns:
        DiscountCodeValidationResponse with discount details; ``discounted_price`` is
        ``None`` when the tier prices seats by category.

    Raises:
        HttpError: If the discount code is invalid or not applicable.
    """
    from events import schema

    if user.is_anonymous:
        dc = validate_discount_code_anonymous(code, organization, tier)
    else:
        dc = validate_discount_code(code, organization, tier, user, batch_size=1)

    # Truthiness, not parse_price_map: this must not start raising on a legacy malformed
    # map (same reasoning as `should_stamp_price_paid`).
    discounted_price = None
    if not tier.category_prices:
        # The same ONLINE floor checkout applies in build_batch_pricing (#1648).
        base_price = online_quote_floor(tier.price, tier.payment_method)
        discounted_price = min(
            online_quote_floor(calculate_discounted_unit_price(base_price, dc), tier.payment_method), base_price
        ).quantize(Decimal("0.01"))
    return schema.DiscountCodeValidationResponse(
        valid=True,
        discount_type=DiscountCode.DiscountType(dc.discount_type),
        discount_value=dc.discount_value,
        discounted_price=discounted_price,
    )


def calculate_discounted_unit_price(base_price: Decimal, discount_code: DiscountCode) -> Decimal:
    """Apply a discount code to one unit price.

    The per-unit primitive. ``calculate_discounted_price`` is the flat-tier
    special case (``base_price = tier.price``); per-seat category pricing feeds
    each seat's own resolved price in here instead.

    Args:
        base_price: The pre-discount unit price.
        discount_code: The validated discount code.

    Returns:
        The discounted unit price (2 decimal places, non-negative).
    """
    if discount_code.discount_type == DiscountCode.DiscountType.PERCENTAGE:
        discounted = (base_price * (Decimal("100") - discount_code.discount_value) / Decimal("100")).quantize(
            Decimal("0.01")
        )
        return max(discounted, Decimal("0.00"))

    # FIXED_AMOUNT
    return max((base_price - discount_code.discount_value).quantize(Decimal("0.01")), Decimal("0.00"))


def calculate_unit_discount_amount(base_price: Decimal, discount_code: DiscountCode) -> Decimal:
    """Calculate how much a discount code subtracts from one unit price.

    Args:
        base_price: The pre-discount unit price.
        discount_code: The validated discount code.

    Returns:
        The discount amount for that unit (never negative, never above ``base_price``).
    """
    return base_price - calculate_discounted_unit_price(base_price, discount_code)


def calculate_discounted_price(tier: TicketTier, discount_code: DiscountCode) -> Decimal:
    """Calculate the discounted price for a tier.

    Args:
        tier: The ticket tier.
        discount_code: The validated discount code.

    Returns:
        The discounted unit price (2 decimal places, non-negative).
    """
    return calculate_discounted_unit_price(tier.price, discount_code)


def calculate_discount_amount(tier: TicketTier, discount_code: DiscountCode) -> Decimal:
    """Calculate the discount amount (how much is subtracted from the original price).

    Args:
        tier: The ticket tier.
        discount_code: The validated discount code.

    Returns:
        The discount amount per ticket.
    """
    return calculate_unit_discount_amount(tier.price, discount_code)


def apply_discount(discount_code: DiscountCode, user: RevelUser, batch_size: int) -> None:
    """Atomically verify limits and increment the usage counter.

    Must be called inside @transaction.atomic, AFTER bulk_create. Uses
    select_for_update to serialize concurrent access and prevent exceeding
    usage limits. The per-user ticket count already includes tickets created
    by bulk_create in the current transaction.

    Args:
        discount_code: The discount code to increment.
        user: The purchasing user.
        batch_size: Number of tickets purchased.

    Raises:
        HttpError: If usage limits are exceeded (rolls back the transaction).
    """
    dc = get_object_or_404(DiscountCode.objects.select_for_update(), pk=discount_code.pk)

    # Re-check global limit under lock
    if dc.max_uses is not None and dc.times_used + batch_size > dc.max_uses:
        raise HttpError(400, str(_("This discount code has reached its usage limit.")))

    # Re-check per-user limit under lock.
    # user_usage already includes tickets from this transaction's bulk_create.
    user_usage = (
        Ticket.objects.filter(
            discount_code=dc,
            user=user,
        )
        .exclude(status=Ticket.TicketStatus.CANCELLED)
        .count()
    )
    if user_usage > dc.max_uses_per_user:
        raise HttpError(400, str(_("You have already used this discount code the maximum number of times.")))

    DiscountCode.objects.filter(pk=dc.pk).update(times_used=F("times_used") + batch_size)
    logger.info(
        "discount_code_applied",
        code=discount_code.code,
        batch_size=batch_size,
    )


def release_discount_uses(discount_code_ids: t.Iterable[UUID | None], *, also_lock: t.Collection[UUID] = ()) -> None:
    """Give back the uses taken by PENDING tickets that are being removed or cancelled.

    Counterpart of :func:`apply_discount` for **unfinished checkouts only**: pass one
    ``discount_code_id`` per ticket that was *still PENDING* when the calling route removed
    or cancelled it (``None`` entries, tickets without a code, are ignored). A confirmed
    (ACTIVE / CHECKED_IN) ticket that is cancelled or refunded later keeps its use, so
    callers must not pass those.

    Callers derive the ids only after locking the rows that serialize the release (the
    batch's Payment rows, or the ticket row for a single cancel), filtered to tickets that are
    still PENDING, so a ticket released by one route (for example a user cancelling a pending
    ticket) is never released again by another (the payment sweep). The decrement is floored
    at zero.

    Lock order: the ``DiscountCode`` rows are locked after the ticket tiers (``apply_discount``
    also runs after the tier lock and ticket creation in checkout), and in pk order so
    concurrent releases cannot deadlock. Never call this before locking tiers.

    Args:
        discount_code_ids: One entry per released PENDING ticket.
        also_lock: More codes to lock in the same pk-ordered pass, also when there is no use to give back (a
            delete that deactivates codes, #1812). The delete then takes one DiscountCode pass.
    """
    per_code: Counter[UUID] = Counter(cid for cid in discount_code_ids if cid is not None)
    lock_ids = set(per_code) | set(also_lock)
    if not lock_ids:
        return
    # Materialise to take the row locks in pk order.
    list(DiscountCode.objects.select_for_update().filter(pk__in=lock_ids).order_by("pk").values_list("pk", flat=True))
    if not per_code:
        return
    for code_id, count in sorted(per_code.items()):
        DiscountCode.objects.filter(pk=code_id).update(times_used=Greatest(F("times_used") - count, Value(0)))
    logger.info("discount_uses_released", released=sum(per_code.values()), codes=len(per_code))


def release_uses_of_pending_tickets(tickets: QuerySet[Ticket], *, also_lock: t.Collection[UUID] = ()) -> None:
    """Give back the uses of the PENDING ``tickets`` that a cascade delete is about to remove.

    Deleting an event, a ticket tier or an event series cascade-deletes its tickets, and a PENDING
    one is an unfinished checkout, so its use goes back (confirmed tickets keep theirs). Call it inside
    the same transaction, before the delete.

    Locks follow the canonical order: the candidate tickets' Payment rows (offline tickets have
    none), then their TicketTier rows, then the Ticket rows themselves (serializing with user and
    organizer cancels, which lock the ticket row), each in pk order. Candidates are every coded ticket in
    scope regardless of status; only then are those that are still PENDING re-queried and passed to
    :func:`release_discount_uses`, which locks the DiscountCode rows last. Account deletion releases its
    uses in :func:`events.service.account_deletion_service.release_capacity_of_account`.
    """
    # Status is deliberately not filtered here: a coded ticket may be moved back to PENDING (organizer
    # unconfirm) before we hold its lock, so the PENDING check happens only under the locks below.
    candidates = tickets.filter(discount_code_id__isnull=False)
    ticket_ids = list(candidates.values_list("pk", flat=True))
    if not ticket_ids:
        release_discount_uses((), also_lock=also_lock)  # no use to give back: still lock ``also_lock``
        return
    list(
        Payment.objects.select_for_update().filter(ticket_id__in=ticket_ids).order_by("pk").values_list("pk", flat=True)
    )
    tier_ids = Ticket.objects.filter(pk__in=ticket_ids).values_list("tier_id", flat=True)
    list(TicketTier.objects.select_for_update().filter(pk__in=tier_ids).order_by("pk").values_list("pk", flat=True))
    list(Ticket.objects.select_for_update().filter(pk__in=ticket_ids).order_by("pk").values_list("pk", flat=True))
    still_pending = Ticket.objects.filter(
        pk__in=ticket_ids, status=Ticket.TicketStatus.PENDING, discount_code_id__isnull=False
    )
    release_discount_uses(still_pending.values_list("discount_code_id", flat=True), also_lock=also_lock)
