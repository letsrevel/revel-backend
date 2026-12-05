"""Redact one-time link tokens from the copy of an email kept in the EmailLog (#1723)."""

import re

REDACTED = "[redacted]"

# Query-string tokens (``sig`` is the signed download/pass URL): password reset, verification, email change/revert, deletion, ownership transfer,
# confirm-action, contact-email verification, opt-out and the referral invitation.
_QUERY_TOKEN = re.compile(r"([?&;](?:token|referral_invite|sig)=)[^&;\s\"'<>)]+")
# Tokens carried in the path: member-register invitations, org membership invitations, event claim links.
_PATH_TOKEN = re.compile(r"(/(?:member-invite|join/org|claim-invitation)/)[^/?&;#\s\"'<>)]+")


def redact_link_tokens(text: str) -> str:
    """Return ``text`` with the secret part of every one-time link replaced by ``[redacted]``.

    Only the stored log copy goes through this; the email that is sent keeps its working links.
    """
    return _PATH_TOKEN.sub(rf"\1{REDACTED}", _QUERY_TOKEN.sub(rf"\1{REDACTED}", text))
