"""All wording about day memberships for other people (#2072): the organizer notice and the email.

This module is the only home of this text. A change of the notice also changes ``NOTICE_VERSION``.
The ``{hours}`` placeholder is ``settings.DAY_MEMBER_RETENTION_HOURS``.
"""

from django.conf import settings
from django.utils.translation import gettext_lazy as _

NOTICE_VERSION = "2026-12-29"

# Markdown; the organizer confirms it once for each tier with a limit above 1. Read it with ``notice_text``.
_NOTICE_HEADING = _("**Day memberships for other people**")
_NOTICE_BULLETS = (
    _(
        "Buyers will enter the name and email address of the people they buy for. Your organization is the "
        "controller of this data. Revel processes it for you under Section 14.4 of the Terms."
    ),
    _(
        "We email each person their ticket, in your organization's name, and one message if the ticket is cancelled. "
        "The ticket email says who entered their data. It has your contact address, the required texts of the event "
        "and the tier, and a link to delete their data."
    ),
    _(
        "We delete the data of a person who does not check in within {hours} hours after the event ends, or after "
        "check-in closes if that is later. We delete it at once when they ask. We also delete it when "
        "the ticket is cancelled, after one message to a person who already got the ticket email."
    ),
    _(
        "A person becomes a day member only at the check-in. The check-in counts as their joining and as acceptance "
        "of the required texts."
    ),
    _(
        "A check-in cannot give consent, for example for photos or a newsletter. Do not put a consent in a required "
        "checkbox. Optional checkboxes are not shown to these people."
    ),
    _(
        "If staff scan the buyer's copy of a ticket, they confirm the person's name and tell the person that the "
        "check-in makes them a day member."
    ),
    _("Your own privacy notice covers this processing."),
)


def notice_text() -> str:
    """The organizer notice as markdown, in the active language."""
    bullets = "\n".join(
        f"- {str(bullet).format(hours=settings.DAY_MEMBER_RETENTION_HOURS)}" for bullet in _NOTICE_BULLETS
    )
    return f"{_NOTICE_HEADING}\n\n{bullets}"


# The email to the person, in the order of the email.
EMAIL_SUBJECT = _("Your ticket for {event} from {buyer}")
EMAIL_SUBJECT_UNNAMED_BUYER = _("Your ticket for {event}")
# For ``{buyer}`` when the buyer's name is not usable: at the start of a sentence, and inside one.
EMAIL_UNNAMED_BUYER = _("Someone who bought tickets")
EMAIL_UNNAMED_BUYER_INLINE = _("the person who bought the ticket")
EMAIL_INTRO = _(
    "{buyer} bought a ticket for you for {event} ({details}) and gave us your name and email address "
    "so that we can send it to you."
)
EMAIL_OPEN_TICKET = _("Open my ticket")
EMAIL_MEMBERSHIP_HEADING = _("Day membership.")
EMAIL_MEMBERSHIP = _(
    "This ticket includes a day membership in {organizer}. You become a day member only when you check in at the "
    "event. By checking in, you join {organizer} for this event and accept the texts below. We record the time of "
    "the check-in."
)
EMAIL_NO_CHECK_IN = _(
    "If you do not check in, you do not become a member, and your name and email address are deleted within "
    "{hours} hours after the event ends, or after check-in closes if that is later."
)
EMAIL_REFUSE = _("You do not want this?")
EMAIL_DELETE = _("Delete my data now")
EMAIL_AFTER_DELETE = _("The ticket goes back to {buyer}, and you get no further email about this ticket.")
EMAIL_TEXTS_HEADING = _("Texts you accept at the check-in")
EMAIL_DATA_HEADING = _("Your data.")
EMAIL_MEMBERSHIP_NO_TEXTS = _(
    "This ticket includes a day membership in {organizer}. You become a day member only when you check in at the "
    "event. By checking in, you join {organizer} for this event. We record the time of the check-in."
)
# For ``{controller}`` in EMAIL_DATA: the organizer alone, or with a contact address.
EMAIL_CONTROLLER = _("{organizer} ({contact})")
EMAIL_SUPPORT_CONTACT = _("{email}, for {organizer}")
# For ``{record}`` in EMAIL_DATA.
EMAIL_RECORD_WITH_TEXTS = _("with the texts above and the time")
EMAIL_RECORD_NO_TEXTS = _("with the time of the check-in")
EMAIL_DATA = _(
    "{controller} is responsible for your data. Revel (letsrevel.io) stores it and sends the emails about this "
    "ticket for {organizer}. We hold your name and email address, which we received from {buyer}. They are used "
    "only to send you this ticket, to tell you if it is cancelled, to admit you, and, if you check in, to enter "
    "your day membership in {organizer}'s member register {record}. The legal basis is the legitimate interest in"
    " delivering a ticket that was ordered for you (Art. 6(1)(f) GDPR) and, after the check-in, your membership. "
    "{organizer}'s staff and our hosting and email providers can see the data. After a check-in the register "
    "entry stays with {organizer}. You can ask {organizer} for access, correction or deletion, you can object, "
    "and you can complain to a data protection authority (in Austria: dsb.gv.at). Details: {privacy_url}."
)
EMAIL_SERVICE_NOTE = _(
    "This is a service message about your ticket. You get another one only if your ticket is cancelled. "
    "You will receive no advertising."
)
# About the PDF and the wallet passes. The email and the page show it.
EMAIL_FILES = _(
    "A ticket that you downloaded or added to a wallet stays there. Its code stops working when your data is deleted "
    "or the ticket is cancelled."
)

# The email to the person when their ticket is cancelled. The data is erased right after it.
CANCEL_SUBJECT = _("Your ticket for {event} is cancelled")
CANCEL_INTRO = _("Your ticket for {event} ({date}) is cancelled. You cannot check in with it any more.")
CANCEL_INTRO_EVENT = _("{event} ({date}) is cancelled. Your ticket is not valid any more.")
CANCEL_NO_MEMBER = _("You did not become a member of {organizer} through this ticket.")
CANCEL_DELETED = _(
    "We delete your name and email address from this ticket right after this email. You get no further email about it."
)
CANCEL_CONTACT = _("Do you have a question? Contact {controller}.")
