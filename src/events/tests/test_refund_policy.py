"""Unit tests for RefundPolicy Pydantic validation."""

import itertools
import random
import typing as t
from decimal import Decimal

import pytest
from pydantic import BaseModel, Field, ValidationError, model_validator

from events.schema.ticket_tier import TicketTierCreateSchema, TicketTierUpdateSchema
from events.utils.refund_policy import (
    MAX_CANCELLATION_DEADLINE_MINUTES,
    RefundPolicy,
    RefundPolicyInput,
    RefundPolicyTier,
    effective_cancellation_deadline_minutes,
    sync_cancellation_deadline,
    validate_refund_policy,
)


class TestRefundPolicyTierValidation:
    def test_valid_tier(self) -> None:
        tier = RefundPolicyTier(hours_before_event=48, refund_percentage=Decimal("100"))
        assert tier.hours_before_event == 48
        assert tier.refund_percentage == Decimal("100")

    def test_hours_cannot_be_negative(self) -> None:
        with pytest.raises(ValidationError):
            RefundPolicyTier(hours_before_event=-1, refund_percentage=Decimal("50"))

    def test_percentage_must_be_in_0_100(self) -> None:
        with pytest.raises(ValidationError):
            RefundPolicyTier(hours_before_event=1, refund_percentage=Decimal("101"))
        with pytest.raises(ValidationError):
            RefundPolicyTier(hours_before_event=1, refund_percentage=Decimal("-1"))


class TestRefundPolicyTierMinutes:
    """#1768: brackets take minutes; hours stays as a deprecated alias."""

    def test_hours_only_derives_minutes(self) -> None:
        tier = RefundPolicyTier.model_validate({"hours_before_event": 2, "refund_percentage": "50"})
        assert (tier.minutes_before_event, tier.hours_before_event) == (120, 2)

    def test_minutes_only_derives_hours_rounded_down(self) -> None:
        tier = RefundPolicyTier.model_validate({"minutes_before_event": 1110, "refund_percentage": "50"})
        assert (tier.minutes_before_event, tier.hours_before_event) == (1110, 18)

    def test_both_sent_minutes_win(self) -> None:
        tier = RefundPolicyTier.model_validate(
            {"minutes_before_event": 90, "hours_before_event": 48, "refund_percentage": "50"}
        )
        assert (tier.minutes_before_event, tier.hours_before_event) == (90, 1)

    def test_neither_is_rejected(self) -> None:
        with pytest.raises(ValidationError, match="minutes_before_event"):
            RefundPolicyTier.model_validate({"refund_percentage": "50"})

    def test_negative_minutes_rejected(self) -> None:
        with pytest.raises(ValidationError):
            RefundPolicyTier.model_validate({"minutes_before_event": -1, "refund_percentage": "50"})

    def test_dump_contains_both_keys(self) -> None:
        policy = RefundPolicy.model_validate({"tiers": [{"minutes_before_event": 90, "refund_percentage": "50"}]})
        dumped = policy.model_dump(mode="json")["tiers"][0]
        assert dumped["minutes_before_event"] == 90
        assert dumped["hours_before_event"] == 1

    @pytest.mark.parametrize("hours", ["48", 48.0])
    def test_coercible_legacy_hours_derive_minutes(self, hours: t.Any) -> None:
        """A legacy hours value that pydantic coerces to int still fills minutes (not the default 0)."""
        tier = RefundPolicyTier.model_validate({"hours_before_event": hours, "refund_percentage": "50"})
        assert (tier.minutes_before_event, tier.hours_before_event) == (2880, 48)

    def test_null_minutes_falls_back_to_hours(self) -> None:
        tier = RefundPolicyTier.model_validate(
            {"minutes_before_event": None, "hours_before_event": 3, "refund_percentage": "50"}
        )
        assert (tier.minutes_before_event, tier.hours_before_event) == (180, 3)

    def test_string_hours_policy_keeps_its_brackets(self) -> None:
        policy = RefundPolicy.model_validate(
            {
                "tiers": [
                    {"hours_before_event": "48", "refund_percentage": "100"},
                    {"hours_before_event": "24", "refund_percentage": "50"},
                ]
            }
        )
        assert [tier.minutes_before_event for tier in policy.tiers] == [2880, 1440]

    def test_two_brackets_in_the_same_hour_are_refused_for_now(self) -> None:
        """Transitional (#1768): 100 and 90 minutes both mirror to hour 1, which the previous release rejects."""
        with pytest.raises(ValidationError, match="cannot fall in the same hour"):
            RefundPolicyInput.model_validate(
                {
                    "tiers": [
                        {"minutes_before_event": 100, "refund_percentage": "100"},
                        {"minutes_before_event": 90, "refund_percentage": "50"},
                    ]
                }
            )

    def test_brackets_in_different_hours_keep_minute_precision(self) -> None:
        policy = RefundPolicyInput.model_validate(
            {
                "tiers": [
                    {"minutes_before_event": 1110, "refund_percentage": "100"},
                    {"minutes_before_event": 1020, "refund_percentage": "50"},
                ]
            }
        )
        assert [(b.minutes_before_event, b.hours_before_event) for b in policy.tiers] == [(1110, 18), (1020, 17)]

    def test_1110_and_1080_minutes_share_hour_18_and_are_refused_for_now(self) -> None:
        with pytest.raises(ValidationError, match="cannot fall in the same hour"):
            RefundPolicyInput.model_validate(
                {
                    "tiers": [
                        {"minutes_before_event": 1110, "refund_percentage": "100"},
                        {"minutes_before_event": 1080, "refund_percentage": "50"},
                    ]
                }
            )

    def test_equal_minutes_rejected_even_when_hours_differ_in_input(self) -> None:
        with pytest.raises(ValidationError, match="minutes_before_event"):
            RefundPolicy.model_validate(
                {
                    "tiers": [
                        {"minutes_before_event": 90, "refund_percentage": "100"},
                        {"minutes_before_event": 90, "hours_before_event": 0, "refund_percentage": "50"},
                    ]
                }
            )


class TestCancellationDeadlineHelpers:
    @pytest.mark.parametrize(
        ("minutes", "hours", "expected"),
        [
            (90, 1, 90),  # in step: minute precision counts
            (0, 0, 0),
            (None, 2, 120),  # legacy row: hours only
            (None, None, None),
            (2880, 24, 1440),  # the previous release changed hours only: hours wins over stale minutes
            (2880, None, None),  # the previous release cleared the deadline
        ],
    )
    def test_effective_minutes(self, minutes: int | None, hours: int | None, expected: int | None) -> None:
        assert effective_cancellation_deadline_minutes(minutes, hours) == expected

    def test_sync_minutes_wins(self) -> None:
        data = {"cancellation_deadline_minutes": 150, "cancellation_deadline_hours": 99}
        sync_cancellation_deadline(data)
        assert data == {"cancellation_deadline_minutes": 150, "cancellation_deadline_hours": 2}

    def test_sync_hours_only_overwrites_minutes(self) -> None:
        data: dict[str, t.Any] = {"cancellation_deadline_hours": 3}
        sync_cancellation_deadline(data)
        assert data == {"cancellation_deadline_hours": 3, "cancellation_deadline_minutes": 180}

    def test_sync_null_clears_both(self) -> None:
        data: dict[str, t.Any] = {"cancellation_deadline_minutes": None}
        sync_cancellation_deadline(data)
        assert data == {"cancellation_deadline_minutes": None, "cancellation_deadline_hours": None}

    def test_sync_leaves_unrelated_payload_alone(self) -> None:
        data: dict[str, t.Any] = {"name": "x"}
        sync_cancellation_deadline(data)
        assert data == {"name": "x"}


class TestRefundPolicyValidation:
    def test_single_tier_policy_is_valid(self) -> None:
        policy = RefundPolicy(
            tiers=[RefundPolicyTier(hours_before_event=24, refund_percentage=Decimal("100"))],
            flat_fee=Decimal("0"),
        )
        assert len(policy.tiers) == 1

    def test_multi_tier_strictly_descending_hours_is_valid(self) -> None:
        policy = RefundPolicy(
            tiers=[
                RefundPolicyTier(hours_before_event=168, refund_percentage=Decimal("100")),
                RefundPolicyTier(hours_before_event=48, refund_percentage=Decimal("50")),
                RefundPolicyTier(hours_before_event=24, refund_percentage=Decimal("25")),
            ]
        )
        assert len(policy.tiers) == 3

    def test_non_descending_hours_rejected(self) -> None:
        with pytest.raises(ValidationError, match="minutes_before_event"):
            RefundPolicy(
                tiers=[
                    RefundPolicyTier(hours_before_event=24, refund_percentage=Decimal("100")),
                    RefundPolicyTier(hours_before_event=48, refund_percentage=Decimal("50")),
                ]
            )

    def test_equal_hours_rejected(self) -> None:
        with pytest.raises(ValidationError, match="minutes_before_event"):
            RefundPolicy(
                tiers=[
                    RefundPolicyTier(hours_before_event=24, refund_percentage=Decimal("100")),
                    RefundPolicyTier(hours_before_event=24, refund_percentage=Decimal("50")),
                ]
            )

    def test_increasing_refund_percentage_rejected(self) -> None:
        with pytest.raises(ValidationError, match="refund_percentage"):
            RefundPolicy(
                tiers=[
                    RefundPolicyTier(hours_before_event=48, refund_percentage=Decimal("50")),
                    RefundPolicyTier(hours_before_event=24, refund_percentage=Decimal("100")),
                ]
            )

    def test_negative_flat_fee_rejected(self) -> None:
        with pytest.raises(ValidationError):
            RefundPolicy(
                tiers=[RefundPolicyTier(hours_before_event=0, refund_percentage=Decimal("50"))],
                flat_fee=Decimal("-1"),
            )


class TestValidateRefundPolicyHelper:
    def test_none_returns_none(self) -> None:
        assert validate_refund_policy(None) is None

    def test_valid_dict_returns_policy(self) -> None:
        result = validate_refund_policy(
            {
                "tiers": [{"hours_before_event": 24, "refund_percentage": "100"}],
                "flat_fee": "0",
            }
        )
        assert isinstance(result, RefundPolicy)
        assert result.tiers[0].hours_before_event == 24

    def test_invalid_dict_raises(self) -> None:
        with pytest.raises(ValidationError):
            validate_refund_policy(
                {
                    "tiers": [
                        {"hours_before_event": 24, "refund_percentage": "50"},
                        {"hours_before_event": 48, "refund_percentage": "100"},
                    ],
                    "flat_fee": "0",
                }
            )


class TestCancellationDeadlineBounds:
    """The tier deadline inputs are bounded, so ``hours * 60`` can never overflow the int32 minutes column."""

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("cancellation_deadline_minutes", MAX_CANCELLATION_DEADLINE_MINUTES + 1),
            ("cancellation_deadline_hours", MAX_CANCELLATION_DEADLINE_MINUTES // 60 + 1),
            ("cancellation_deadline_hours", 40_000_000),
        ],
    )
    @pytest.mark.parametrize("schema", [TicketTierCreateSchema, TicketTierUpdateSchema])
    def test_over_the_bound_is_rejected(self, schema: type[t.Any], field: str, value: int) -> None:
        with pytest.raises(ValidationError) as exc_info:
            schema.model_validate({field: value})
        # Judge the bound itself: the create schema also reports its missing required fields.
        assert any(e["loc"] == (field,) and e["type"] == "less_than_equal" for e in exc_info.value.errors())

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("cancellation_deadline_minutes", MAX_CANCELLATION_DEADLINE_MINUTES),
            ("cancellation_deadline_hours", MAX_CANCELLATION_DEADLINE_MINUTES // 60),
        ],
    )
    def test_at_the_bound_is_accepted(self, field: str, value: int) -> None:
        assert getattr(TicketTierUpdateSchema.model_validate({field: value}), field) == value


class _PreviousReleaseRefundPolicyTier(BaseModel):
    """Frozen copy of the bracket model of the release before #1768 (hours only)."""

    hours_before_event: int = Field(ge=0)
    refund_percentage: Decimal = Field(ge=0, le=100, max_digits=5, decimal_places=2)


class _PreviousReleaseRefundPolicy(BaseModel):
    """Frozen copy of the policy model of the release before #1768, with its ordering validator."""

    tiers: list[_PreviousReleaseRefundPolicyTier] = Field(min_length=1)
    flat_fee: Decimal = Field(default=Decimal("0"), ge=0, max_digits=10, decimal_places=2)

    @model_validator(mode="after")
    def _validate_monotonic(self) -> t.Self:
        for prev, curr in itertools.pairwise(self.tiers):
            if curr.hours_before_event >= prev.hours_before_event:
                raise ValueError("hours_before_event must be strictly descending across tiers")
            if curr.refund_percentage > prev.refund_percentage:
                raise ValueError("refund_percentage must be monotonically non-increasing across tiers")
        return self


class TestPreviousReleaseCanReadNewPolicies:
    """Rollback safety (#1768): every policy this release accepts, the previous release parses too."""

    def test_random_minute_policies_accepted_now_parse_in_the_previous_release(self) -> None:
        rng = random.Random(1768)
        accepted = 0
        for _ in range(2000):
            minutes = sorted(rng.sample(range(0, 72 * 60), rng.randint(1, 5)), reverse=True)
            pcts = sorted((rng.randint(0, 100) for _ in minutes), reverse=True)
            raw = {
                "tiers": [{"minutes_before_event": m, "refund_percentage": str(p)} for m, p in zip(minutes, pcts)],
                "flat_fee": "1.50",
            }
            try:
                policy = RefundPolicyInput.model_validate(raw)
            except ValidationError:
                continue
            accepted += 1
            stored = policy.model_dump(mode="json")
            _PreviousReleaseRefundPolicy.model_validate(stored)  # raises if a rollback could not read it
        assert accepted > 100  # the sample really exercises the accepted space

    def test_same_hour_brackets_would_break_the_previous_release(self) -> None:
        """Why the transitional rule exists: without it, this policy would be stored and the old reader rejects it."""
        stored = {
            "tiers": [
                {"minutes_before_event": 100, "hours_before_event": 1, "refund_percentage": "100"},
                {"minutes_before_event": 90, "hours_before_event": 1, "refund_percentage": "50"},
            ]
        }
        with pytest.raises(ValidationError):
            _PreviousReleaseRefundPolicy.model_validate(stored)


class TestSameHourRuleIsWriteOnly:
    """The transitional rule (#1768) must never turn a stored policy or snapshot into "no refund"."""

    SAME_HOUR = {
        "tiers": [
            {"minutes_before_event": 100, "hours_before_event": 1, "refund_percentage": "100"},
            {"minutes_before_event": 90, "hours_before_event": 1, "refund_percentage": "50"},
        ]
    }

    def test_stored_same_hour_policy_still_loads(self) -> None:
        policy = validate_refund_policy(self.SAME_HOUR)
        assert policy is not None
        assert [b.minutes_before_event for b in policy.tiers] == [100, 90]

    @pytest.mark.parametrize("schema", [TicketTierCreateSchema, TicketTierUpdateSchema])
    def test_tier_write_schemas_refuse_it(self, schema: type[t.Any]) -> None:
        with pytest.raises(ValidationError, match="cannot fall in the same hour"):
            schema.model_validate({"refund_policy": self.SAME_HOUR})
