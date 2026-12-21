"""Pydantic schemas + helpers for the per-tier ticket refund policy.

This module is pure utility — no DB access, no imports from services.
Safe to import from models, admin, and service code alike.
"""

import itertools
import typing as t
from decimal import Decimal

from pydantic import BaseModel, Field, model_validator

# Ten years. Keeps ``hours * 60`` inside the int32 minutes column (an overflow would be a 500, not a 422).
MAX_CANCELLATION_DEADLINE_MINUTES = 10 * 366 * 24 * 60

_UNIT_KEYS = frozenset({"minutes_before_event", "hours_before_event"})


class RefundPolicyTier(BaseModel):
    """One bracket of the refund policy: refund X% if cancelling at least N minutes before event.

    Input accepts ``minutes_before_event``, the legacy ``hours_before_event``, or both (minutes win).
    Output and storage always carry both keys, so the previous release can still read new data.
    """

    # Both fields have defaults only so that clients may send either one. The before-validator
    # requires at least one; the after-validator fills in the other from the coerced value.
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
    def _require_one_unit(cls, data: t.Any) -> t.Any:
        """Drop null unit keys and require at least one of them.

        Raises:
            ValueError: if neither field is present.
        """
        if not isinstance(data, dict):
            return data
        cleaned = {k: v for k, v in data.items() if not (k in _UNIT_KEYS and v is None)}
        if not _UNIT_KEYS & cleaned.keys():
            raise ValueError("minutes_before_event (or the deprecated hours_before_event) is required")
        return cleaned

    @model_validator(mode="after")
    def _fill_missing_unit(self) -> t.Self:
        """Derive the unit that was not sent, from the value pydantic has already coerced to ``int``.

        Minutes win. Hours is derived, so a client that round-trips both cannot make them disagree.
        """
        if "minutes_before_event" in self.model_fields_set:
            self.hours_before_event = self.minutes_before_event // 60
        else:
            self.minutes_before_event = self.hours_before_event * 60
        return self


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


# Transitional (#1768): the previous release reads the ``hours_before_event`` mirror and rejects equal hours, so two
# brackets in the same hour would break it after an image-only rollback. Only writes check this: stored policies and
# snapshots still load through ``RefundPolicy``, so no stored data turns into "no refund". Lift the rule in the
# release that drops the hours mirror (#1948). The docstring is short on purpose: it is the OpenAPI/MCP description.
class RefundPolicyInput(RefundPolicy):
    """A refund policy on write. Two brackets cannot fall in the same hour yet."""

    @model_validator(mode="after")
    def _validate_distinct_hours(self) -> t.Self:
        """Refuse two brackets whose ``minutes_before_event // 60`` is the same.

        Raises:
            ValueError: if the hours mirrors are not strictly descending.
        """
        for prev, curr in itertools.pairwise(self.tiers):
            if curr.hours_before_event >= prev.hours_before_event:
                raise ValueError(
                    "Two refund brackets cannot fall in the same hour before the event yet: "
                    "minutes_before_event // 60 must be strictly descending across tiers"
                )
        return self

    @model_validator(mode="after")
    def _validate_bounded_brackets(self) -> t.Self:
        """Refuse a bracket further out than ``MAX_CANCELLATION_DEADLINE_MINUTES`` (#1949).

        A huge value would overflow the date maths of the cancellation preview. The hours mirror is
        ``minutes // 60``, so one check on minutes covers a legacy hours-only value too.

        Raises:
            ValueError: if a bracket is more than ten years before the event.
        """
        if any(tier.minutes_before_event > MAX_CANCELLATION_DEADLINE_MINUTES for tier in self.tiers):
            raise ValueError(
                f"minutes_before_event must be at most {MAX_CANCELLATION_DEADLINE_MINUTES} "
                f"({MAX_CANCELLATION_DEADLINE_MINUTES // 60} hours)"
            )
        return self


def effective_cancellation_deadline_minutes(minutes: int | None, hours: int | None) -> int | None:
    """Return the self-cancellation deadline in minutes.

    The minutes column counts only while it agrees with the hours column (``minutes // 60 == hours``), which every
    write path of this release keeps true. A writer that knows only hours (the previous release after a rollback)
    leaves stale minutes behind: then the hours value is the organizer's latest choice and wins.
    """
    if minutes is not None and hours is not None and minutes // 60 == hours:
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


def drop_unchanged_deadline_hours(data: dict[str, t.Any], stored_minutes: int | None) -> None:
    """Treat an hours-only update that repeats the stored deadline's hours as no edit (mutates ``data``).

    A client that knows only hours (the web form before its minutes update) sends the hours on every save. When that
    value equals ``stored_minutes // 60`` the organizer did not change the deadline, so the stored minute precision
    stays. A different value, or null, is an edit and still overwrites the minutes (see ``sync_cancellation_deadline``).
    """
    if "cancellation_deadline_minutes" in data or stored_minutes is None:
        return
    hours = data.get("cancellation_deadline_hours")
    if hours is not None and hours == stored_minutes // 60:
        del data["cancellation_deadline_hours"]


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
