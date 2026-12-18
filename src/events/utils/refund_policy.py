"""Pydantic schemas + helpers for the per-tier ticket refund policy.

This module is pure utility — no DB access, no imports from services.
Safe to import from models, admin, and service code alike.
"""

import typing as t
from decimal import Decimal

from pydantic import BaseModel, Field, model_validator


class RefundPolicyTier(BaseModel):
    """One bracket of the refund policy: refund X% if cancelling at least N minutes before event.

    Input accepts ``minutes_before_event``, the legacy ``hours_before_event``, or both (minutes win).
    Output and storage always carry both keys, so the previous release can still read new data.
    """

    # Both fields have defaults only so that clients may send either one; the before-validator
    # guarantees at least one is present and fills in the other.
    minutes_before_event: int = Field(
        default=0,
        ge=0,
        description="Minutes before the event start; 1440 = 1 day. Takes precedence over hours_before_event.",
    )
    hours_before_event: int = Field(
        default=0,
        ge=0,
        description="Deprecated: use minutes_before_event. Whole hours, rounded down.",
    )
    refund_percentage: Decimal = Field(ge=0, le=100, max_digits=5, decimal_places=2)

    @model_validator(mode="before")
    @classmethod
    def _normalize_units(cls, data: t.Any) -> t.Any:
        """Fill ``minutes_before_event`` and ``hours_before_event`` from whichever was sent.

        Raises:
            ValueError: if neither field is present.
        """
        if not isinstance(data, dict):
            return data
        minutes = data.get("minutes_before_event")
        hours = data.get("hours_before_event")
        if minutes is None and hours is None:
            raise ValueError("minutes_before_event (or the deprecated hours_before_event) is required")
        source = hours if minutes is None else minutes
        if isinstance(source, bool) or not isinstance(source, int):
            return data  # let field validation report the type error
        normalized = dict(data)
        if minutes is None:
            normalized["minutes_before_event"] = source * 60
        else:
            # Minutes win. Hours is derived, so a client that round-trips both cannot make them disagree.
            normalized["hours_before_event"] = source // 60
        return normalized


class RefundPolicy(BaseModel):
    """A tier's cancellation refund policy.

    ``tiers`` must be ordered by strictly-descending ``minutes_before_event`` and
    monotonically non-increasing ``refund_percentage`` (a tier offering a higher
    refund percentage later in time than an earlier bracket is rejected).
    """

    tiers: list[RefundPolicyTier] = Field(min_length=1)
    flat_fee: Decimal = Field(default=Decimal("0"), ge=0, max_digits=10, decimal_places=2)

    @model_validator(mode="after")
    def _validate_monotonic(self) -> t.Self:
        """Validate that tiers are ordered correctly.

        Raises:
            ValueError: if ``minutes_before_event`` is not strictly descending, or if
                ``refund_percentage`` is not monotonically non-increasing across tiers.
        """
        for i in range(1, len(self.tiers)):
            prev = self.tiers[i - 1]
            curr = self.tiers[i]
            if curr.minutes_before_event >= prev.minutes_before_event:
                raise ValueError("minutes_before_event must be strictly descending across tiers")
            if curr.refund_percentage > prev.refund_percentage:
                raise ValueError("refund_percentage must be monotonically non-increasing across tiers")
        return self


def effective_cancellation_deadline_minutes(minutes: int | None, hours: int | None) -> int | None:
    """Return the self-cancellation deadline in minutes: minutes, else hours * 60, else ``None``."""
    if minutes is not None:
        return minutes
    if hours is not None:
        return hours * 60
    return None


def sync_cancellation_deadline(data: dict[str, t.Any]) -> None:
    """Keep the two deadline columns in step on a write payload (mutates ``data``).

    Minutes win when both are present. Only keys present in ``data`` trigger a sync, so a
    partial update that touches neither column leaves both untouched.
    """
    if "cancellation_deadline_minutes" in data:
        minutes = data["cancellation_deadline_minutes"]
        data["cancellation_deadline_hours"] = None if minutes is None else minutes // 60
    elif "cancellation_deadline_hours" in data:
        hours = data["cancellation_deadline_hours"]
        data["cancellation_deadline_minutes"] = None if hours is None else hours * 60


def validate_refund_policy(data: dict[str, t.Any] | None) -> RefundPolicy | None:
    """Parse & validate a stored/inbound refund policy dict.

    Args:
        data: Raw dict (e.g. from JSONField) or None.

    Returns:
        ``RefundPolicy`` instance, or ``None`` when ``data`` is ``None``.

    Raises:
        pydantic.ValidationError: if ``data`` is malformed.
    """
    if data is None:
        return None
    return RefundPolicy.model_validate(data)
