"""Tests for EventUserEligibility shape extensions."""

from events.service.event_manager.enums import ReasonCode, Reasons


def test_reasons_and_reason_codes_have_matching_members() -> None:
    """Every Reasons member must have a ReasonCode counterpart with the same name."""
    assert set(Reasons.__members__) == set(ReasonCode.__members__)


def test_reasons_code_property_returns_matching_reasoncode() -> None:
    for reason in Reasons:
        assert reason.code is ReasonCode[reason.name]
