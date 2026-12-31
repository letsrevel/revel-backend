"""Google Wallet save-link service (function-based, stateless)."""

from events.models import HeldSeriesPass, OrganizationMember, Ticket
from events.utils.pass_identity import PassIdentity
from wallet.google.builder import build_membership_payload, build_series_pass_payload, build_ticket_payload
from wallet.google.signer import GooglePassSigner


def ticket_save_url(ticket: Ticket, identity: PassIdentity | None = None) -> str:
    """Build a signed Google Wallet save link for a ticket (``identity`` None: the buyer's own pass)."""
    return GooglePassSigner().save_url(build_ticket_payload(ticket, identity))


def series_pass_save_url(held_pass: HeldSeriesPass) -> str:
    """Build a signed Google Wallet save link for a held series pass."""
    return GooglePassSigner().save_url(build_series_pass_payload(held_pass))


def membership_save_url(member: OrganizationMember) -> str:
    """Build a signed Google Wallet save link for a membership card."""
    return GooglePassSigner().save_url(build_membership_payload(member))
