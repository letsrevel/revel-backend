"""Errors of day memberships for other people (#2072). ``code`` is part of the API contract."""

import typing as t
from uuid import UUID

from django.utils.translation import gettext_lazy as _

from events.schema.day_member import DayMemberErrorCode

if t.TYPE_CHECKING:
    from django_stubs_ext import StrPromise


class DayMemberError(Exception):
    """Base class. ``str(exc)`` is the translated message for the client."""

    code: t.ClassVar[DayMemberErrorCode]
    default_message: t.ClassVar["str | StrPromise"]

    def __init__(self, message: str | None = None, *, tier_id: UUID | None = None, index: int | None = None) -> None:
        """Use ``message``, or the default message of the class.

        Args:
            message: The translated message.
            tier_id: The tier of the first refused ticket of a cart.
            index: Its position in the ``tickets`` of that tier.
        """
        super().__init__(message or str(self.default_message))
        self.tier_id = tier_id
        self.index = index


class DayMemberCheckInError(DayMemberError):
    """Refusal of a check-in: 409 with the body of ``DayMemberCheckInErrorSchema``."""


class DayMemberRequiredError(DayMemberError):
    """More than one ticket without a person."""

    code = DayMemberErrorCode.REQUIRED
    default_message = _("Enter a name and an email address for each additional ticket.")


class DayMemberNotAllowedError(DayMemberError):
    """The tier takes no other people."""

    code = DayMemberErrorCode.NOT_ALLOWED
    default_message = _("This ticket cannot be bought for another person.")


class DayMemberDuplicateError(DayMemberError):
    """The email address is used twice."""

    code = DayMemberErrorCode.DUPLICATE
    default_message = _("Each person needs a different email address.")


class DayMemberIsBuyerError(DayMemberError):
    """The buyer entered their own email address."""

    code = DayMemberErrorCode.IS_BUYER
    default_message = _("Do not enter your own email address for another person.")


class DayMemberDeclinedError(DayMemberError):
    """The address deleted its data, so this buyer cannot enter it again for this event."""

    code = DayMemberErrorCode.DECLINED
    default_message = _("This email address cannot be entered again for this event.")


class DayMemberRefusedError(DayMemberError):
    """The person could not buy their own ticket either. The answer does not say why."""

    code = DayMemberErrorCode.REFUSED
    default_message = _(
        "This ticket cannot be bought for this person. They can contact the organizer or buy their own ticket."
    )


class DayMemberLimitError(DayMemberError):
    """A limit is reached. The message does not say which one."""

    code = DayMemberErrorCode.LIMIT
    default_message = _("You cannot enter more people at the moment. Try again later.")


class DayMemberConfirmedError(DayMemberError):
    """The person checked in, so the register rules apply."""

    code = DayMemberErrorCode.CONFIRMED
    default_message = _("The membership is confirmed. Contact the organizer.")


class DayMemberMissingError(DayMemberCheckInError):
    """Check-in of a ticket that has no person."""

    code = DayMemberErrorCode.MISSING
    default_message = _("This ticket has no person.")


class DayMemberNotInformedError(DayMemberCheckInError):
    """Check-in of a person who did not get the email."""

    code = DayMemberErrorCode.NOT_INFORMED
    default_message = _("The email to this person was not sent yet.")


class DayMemberConfirmPersonError(DayMemberCheckInError):
    """Check-in without the person's own code: staff must confirm who is there."""

    code = DayMemberErrorCode.CONFIRM_PERSON
    default_message = _("Check that this person is there.")

    def __init__(
        self,
        full_name: str,
        organization_name: str,
        texts: list[str],
        message: str | None = None,
        *,
        banned: bool = False,
    ) -> None:
        """Keep what staff must see and say.

        Args:
            full_name: The person of the ticket.
            organization_name: The organization that the person joins.
            texts: The markdown texts that the check-in accepts.
            message: The translated message.
            banned: The person gets no membership; False for app tokens.
        """
        super().__init__(message)
        self.banned = banned
        self.full_name = full_name
        self.organization_name = organization_name
        self.texts = texts


class DayMemberNoticeRequiredError(DayMemberError):
    """A limit above 1 needs the current organizer notice."""

    code = DayMemberErrorCode.NOTICE_REQUIRED
    default_message = _("Confirm the notice about buying for other people.")


class DayMemberContactRequiredError(DayMemberError):
    """The organizer notice needs a verified contact email."""

    code = DayMemberErrorCode.CONTACT_REQUIRED
    default_message = _("Add and verify a contact email address for your organization first.")
