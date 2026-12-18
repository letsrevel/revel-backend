"""Unit tests for RefundPolicy Pydantic validation."""

import typing as t
from decimal import Decimal

import pytest
from pydantic import ValidationError

from events.schema.ticket_tier import TicketTierCreateSchema, TicketTierUpdateSchema
from events.utils.refund_policy import (
    MAX_CANCELLATION_DEADLINE_MINUTES,
    RefundPolicy,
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

    def test_brackets_less_than_an_hour_apart_are_allowed(self) -> None:
        policy = RefundPolicy.model_validate(
            {
                "tiers": [
                    {"minutes_before_event": 100, "refund_percentage": "100"},
                    {"minutes_before_event": 90, "refund_percentage": "50"},
                ]
            }
        )
        assert [tier.minutes_before_event for tier in policy.tiers] == [100, 90]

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
