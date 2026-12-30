"""The pure part of ``events.service.day_member_notice``, which the schemas can import."""

import typing as t

if t.TYPE_CHECKING:
    from events.models import DayMemberNoticeConfirmation, TicketTier


def current_confirmation(tier: "TicketTier") -> "DayMemberNoticeConfirmation | None":
    """The newest confirmation of the tier. A list prefetches ``day_member_notice_confirmations``."""
    return max(tier.day_member_notice_confirmations.all(), key=lambda row: row.confirmed_at, default=None)
