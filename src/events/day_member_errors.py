"""Errors of day memberships for other people (#2072). ``code`` is part of the API contract."""

import typing as t

from django.utils.translation import gettext_lazy as _

if t.TYPE_CHECKING:
    from django_stubs_ext import StrPromise


class DayMemberError(Exception):
    """Base class. ``str(exc)`` is the translated message for the client."""

    code: t.ClassVar[str]
    default_message: t.ClassVar["str | StrPromise"]

    def __init__(self, message: str | None = None) -> None:
        """Use ``message``, or the default message of the class."""
        super().__init__(message or str(self.default_message))


class DayMemberRequiredError(DayMemberError):
    """More than one ticket without a person."""

    code = "day_member_required"
    default_message = _("Enter a name and an email address for each additional ticket.")


class DayMemberNotAllowedError(DayMemberError):
    """The tier takes no other people."""

    code = "day_member_not_allowed"
    default_message = _("This ticket cannot be bought for another person.")


class DayMemberDuplicateError(DayMemberError):
    """The email address is used twice."""

    code = "day_member_duplicate"
    default_message = _("Each person needs a different email address.")


class DayMemberIsBuyerError(DayMemberError):
    """The buyer entered their own email address."""

    code = "day_member_is_buyer"
    default_message = _("Do not enter your own email address for another person.")


class DayMemberDeclinedError(DayMemberError):
    """The address deleted its data, so this buyer cannot enter it again for this event."""

    code = "day_member_declined"
    default_message = _("This email address cannot be entered again for this event.")


class DayMemberLimitError(DayMemberError):
    """A limit is reached. The message does not say which one."""

    code = "day_member_limit"
    default_message = _("You cannot enter more people at the moment. Try again later.")


class DayMemberConfirmedError(DayMemberError):
    """The person checked in, so the register rules apply."""

    code = "day_member_confirmed"
    default_message = _("The membership is confirmed. Contact the organizer.")


class DayMemberMissingError(DayMemberError):
    """Check-in of a ticket that has no person."""

    code = "day_member_missing"
    default_message = _("This ticket has no person.")


class DayMemberNotInformedError(DayMemberError):
    """Check-in of a person who did not get the email."""

    code = "day_member_not_informed"
    default_message = _("The email to this person was not sent yet.")


class DayMemberConfirmPersonError(DayMemberError):
    """Check-in without the person's own code: staff must confirm who is there."""

    code = "day_member_confirm_person"
    default_message = _("Check that this person is there.")

    def __init__(self, full_name: str, message: str | None = None) -> None:
        """Keep the person's name for the answer to staff."""
        super().__init__(message)
        self.full_name = full_name


class DayMemberNoticeRequiredError(DayMemberError):
    """A limit above 1 needs the current organizer notice."""

    code = "day_member_notice_required"
    default_message = _("Confirm the notice about buying for other people.")
