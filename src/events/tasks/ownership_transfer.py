"""Celery task for the ownership transfer notice emails (#1668).

Link tokens are issued here, not by the caller: the raw token goes into the email body only, never into a task
argument (task arguments sit in the broker and in task monitoring). A retried task issues a second token; that is
harmless because tokens are single use and every action re-checks that the transfer is still open.

Links always use the platform frontend, never an organization's custom domain: the organization controls that
domain's DNS, and these links act on accounts.
"""

import dataclasses
import typing as t
from datetime import datetime, timedelta

import structlog
from celery import Task, shared_task
from django.template.loader import render_to_string
from django.utils import formats, timezone, translation
from django.utils.functional import Promise
from django.utils.translation import gettext_lazy as _

from accounts.utils.language import recipient_language
from common.models import SiteSettings
from common.tasks import send_email
from common.utils import render_plain_text
from events.models import OrganizationOwnershipTransfer, OwnershipTransferStatus, OwnershipTransferToken

logger = structlog.get_logger(__name__)

Purpose = OwnershipTransferToken.Purpose
Status = OwnershipTransferStatus
Role = OrganizationOwnershipTransfer.PreviousOwnerRole

OWNER = "owner"
RECIPIENT = "recipient"
CONTACTS = "contacts"  # the organization's contact and billing addresses
CANCEL_LINK_SLACK = timedelta(days=1)

STRIPE_OWNER = _(
    "After the transfer, the new owner controls this organization, its connected Stripe account, its VAT number "
    "and its billing details. Payouts keep going to the connected Stripe account until the new owner connects "
    "another one."
)
STRIPE_RECIPIENT = _(
    "The organization keeps its connected Stripe account, VAT number and billing details. Payouts keep going to "
    "that Stripe account until you connect another one. You become responsible for them when the transfer "
    "completes."
)
STRIPE_ALL = _(
    "The organization keeps its connected Stripe account, VAT number and billing details. Payouts keep going to "
    "that Stripe account until the new owner connects another one."
)
UNCHANGED = _("The owner did not change.")
CANCEL_HINT = _("If you do not want this transfer, use the cancel link below.")


@dataclasses.dataclass(frozen=True)
class NoticeKind:
    """How one kind of notice reads, who gets it, and which link it carries."""

    subject: Promise
    paragraphs: tuple[Promise, ...]
    audience: tuple[str, ...]
    link: str | None = None  # a token purpose; None means no link
    link_label: Promise | None = None
    link_path: str = ""
    needs_status: tuple[str, ...] = ()  # send only in these states (a link must still work)


NOTICE_KINDS: dict[str, NoticeKind] = {
    "confirm": NoticeKind(
        subject=_("Confirm the ownership transfer of {organization}"),
        paragraphs=(
            _("You started to transfer the ownership of {organization} to {recipient_email}."),
            STRIPE_OWNER,
            _("Use the button to confirm. Then we send the offer to the new owner. The link expires in 24 hours."),
            _("If you did not start this transfer, do not use the link, and change your password."),
        ),
        audience=(OWNER,),
        link=Purpose.CONFIRM,
        link_label=_("Confirm the transfer"),
        link_path="/ownership-transfer/confirm",
        needs_status=(Status.PENDING_CONFIRMATION,),
    ),
    "started": NoticeKind(
        subject=_("An ownership transfer of {organization} started"),
        paragraphs=(
            _("The owner started to transfer the ownership of {organization} to {recipient_email}."),
            _("The owner must confirm the transfer from their mailbox."),
            CANCEL_HINT,
        ),
        audience=(CONTACTS,),
        link=Purpose.CANCEL,
        link_label=_("Cancel the transfer"),
        link_path="/ownership-transfer/cancel",
        needs_status=(Status.PENDING_CONFIRMATION,),
    ),
    "offer": NoticeKind(
        subject=_("You are offered the ownership of {organization}"),
        paragraphs=(
            _("{from_name} wants to transfer the ownership of {organization} to you."),
            STRIPE_RECIPIENT,
            _("To accept, sign in with a verified account for this email address. The offer expires on {expires_at}."),
            _(
                "After you accept, there is a waiting period of 48 hours. During this period, you or the owner can "
                "cancel the transfer."
            ),
            _("If you do not want the organization, open the offer and decline it."),
        ),
        audience=(RECIPIENT,),
        link=Purpose.OFFER,
        link_label=_("View the offer"),
        link_path="/ownership-transfer/offer",
        needs_status=(Status.OFFERED,),
    ),
    "offered": NoticeKind(
        subject=_("The ownership offer for {organization} was sent"),
        paragraphs=(
            _("The offer to own {organization} went to {recipient_email}. The offer expires on {expires_at}."),
            CANCEL_HINT,
        ),
        audience=(OWNER, CONTACTS),
        link=Purpose.CANCEL,
        link_label=_("Cancel the transfer"),
        link_path="/ownership-transfer/cancel",
        needs_status=(Status.OFFERED,),
    ),
    "accepted": NoticeKind(
        subject=_("The ownership transfer of {organization} was accepted"),
        paragraphs=(
            _("{recipient_email} accepted the ownership of {organization}."),
            _("The transfer completes on {completes_at}. Until then, the owner or the new owner can cancel it."),
            STRIPE_ALL,
            CANCEL_HINT,
        ),
        audience=(OWNER, RECIPIENT, CONTACTS),
        link=Purpose.CANCEL,
        link_label=_("Cancel the transfer"),
        link_path="/ownership-transfer/cancel",
        needs_status=(Status.ACCEPTED,),
    ),
    "completed": NoticeKind(
        subject=_("Ownership of {organization} changed"),
        paragraphs=(
            _("{new_name} is now the owner of {organization}. The previous owner was {from_name}."),
            STRIPE_ALL,
        ),
        audience=(OWNER, RECIPIENT, CONTACTS),
    ),
    "cancelled": NoticeKind(
        subject=_("The ownership transfer of {organization} ended"),
        paragraphs=(_("The ownership transfer of {organization} was cancelled."), UNCHANGED),
        audience=(OWNER, RECIPIENT, CONTACTS),
    ),
    "expired": NoticeKind(
        subject=_("The ownership transfer of {organization} expired"),
        paragraphs=(_("The ownership transfer of {organization} expired before it was answered."), UNCHANGED),
        audience=(OWNER, RECIPIENT, CONTACTS),
    ),
    "failed": NoticeKind(
        subject=_("The ownership transfer of {organization} did not complete"),
        paragraphs=(
            _("The ownership transfer of {organization} did not complete because a final check failed."),
            UNCHANGED,
        ),
        audience=(OWNER, RECIPIENT, CONTACTS),
    ),
}

STAYS_STAFF = _("The previous owner stays in the organization as a staff member.")
LEAVES = _("The previous owner leaves the organization.")


def _addresses(transfer: OrganizationOwnershipTransfer, audience: tuple[str, ...]) -> list[str]:
    """Distinct addresses (case-insensitive, empty ones skipped) for the audience. The contact address must be verified.

    The recipient is included only once the offer went out: before that, the transfer is between the owner and
    their own mailbox.
    """
    organization = transfer.organization
    candidates: list[str] = []
    if OWNER in audience:
        candidates.append(transfer.from_address)
    offer_went_out = transfer.offered_at is not None or transfer.to_user_id is not None
    if RECIPIENT in audience and offer_went_out:
        candidates.append(transfer.to_user.email if transfer.to_user else transfer.recipient_email)
    if CONTACTS in audience:
        # An unverified contact address could be anyone's: it gets no notice (and no cancel link).
        contact = organization.contact_email if organization.contact_email_verified else ""
        candidates += [contact or "", organization.billing_email or ""]
    seen: set[str] = set()
    result: list[str] = []
    for address in candidates:
        key = address.strip().lower()
        if key and key not in seen:
            seen.add(key)
            result.append(address.strip())
    return result


def _link_lifetime(transfer: OrganizationOwnershipTransfer, purpose: str) -> timedelta:
    """Confirm and offer links live until the step expires (zero when it has: no link is sent).

    Cancel links live until the transfer can end, plus slack.
    """
    now = timezone.now()
    if purpose == Purpose.CANCEL:
        deadline = transfer.completes_at or transfer.expires_at or now
        return max(deadline - now, timedelta(0)) + CANCEL_LINK_SLACK
    return max((transfer.expires_at or now) - now, timedelta(0))


def _format_values(transfer: OrganizationOwnershipTransfer) -> dict[str, str]:
    """Values for the placeholders; dates are formatted in the active language."""

    def date(value: t.Any) -> str:
        return formats.date_format(value, "DATETIME_FORMAT") if value else ""

    return {
        "organization": transfer.organization.name,
        "recipient_email": transfer.recipient_email,
        "from_name": transfer.from_user.display_name if transfer.from_user else transfer.from_user_email,
        "new_name": transfer.to_user.display_name if transfer.to_user else transfer.recipient_email,
        "expires_at": date(transfer.expires_at),
        "completes_at": date(transfer.completes_at),
    }


NOTICE_MAX_RETRIES = 3


@shared_task(name="events.send_ownership_transfer_notice", bind=True, max_retries=NOTICE_MAX_RETRIES)
def send_ownership_transfer_notice(
    self: Task,  # type: ignore[type-arg]
    transfer_id: str,
    kind: str,
    only: list[str] | None = None,
) -> None:
    """Email everyone with a stake in this step of the transfer, one message each, each with its own link.

    A failed address does not stop the others; the task retries only the failed ones, each with a new link. The
    acceptance notice goes to the previous owner first (the others wait if that fails) and is stamped once it
    reaches them (completion waits for it). The admin reason is
    never part of the email.

    Args:
        self: The bound task (for retries).
        transfer_id: Primary key of the ``OrganizationOwnershipTransfer``.
        kind: A key of ``NOTICE_KINDS``.
        only: Send to these addresses of the audience only (a retry, or the beat task's resend).
    """
    notice = NOTICE_KINDS.get(kind)
    if notice is None:
        logger.error("ownership_transfer_notice_unknown_kind", kind=kind)
        return
    transfer = (
        OrganizationOwnershipTransfer.objects.select_related("organization", "from_user", "to_user")
        .filter(pk=transfer_id)
        .first()
    )
    if transfer is None:
        logger.warning("ownership_transfer_notice_missing_transfer", transfer_id=transfer_id)
        return
    if notice.needs_status and transfer.status not in notice.needs_status:
        # The transfer moved on before the email went out; its link would not work.
        logger.info("ownership_transfer_notice_stale", transfer_id=transfer_id, kind=kind, status=transfer.status)
        return
    base_url = SiteSettings.get_solo().frontend_base_url.rstrip("/")
    addresses = _addresses(transfer, notice.audience)
    if only is not None:
        wanted = {a.strip().lower() for a in only}
        addresses = [a for a in addresses if a.lower() in wanted]
    owner = transfer.from_address.strip().lower()
    # The acceptance warning goes to the previous owner first; the others get it only once the owner did, so no one
    # reads an end date the owner was not warned about.
    owner_gate = kind == "accepted" and owner in {a.lower() for a in addresses}
    # ponytail: ``now`` is read before the sends, so a stalled mail server shortens the window by the stall. Two
    # overlapping owner runs can show different dates; the stamp keeps the later one (see stamp_accepted_notice).
    now = timezone.now()
    if owner_gate:
        addresses.sort(key=lambda a: a.lower() != owner)
        _render_restarted_end(transfer, now)
    failed, last_error = _send_all(transfer, kind, notice, addresses, base_url, owner_gate=owner_gate)
    if owner_gate and owner not in {a.lower() for a in failed}:
        from events.service.organization_service.ownership_transfer_flow import stamp_accepted_notice

        stamp_accepted_notice(transfer_id, now, shown_end=transfer.completes_at)
    if failed:
        if self.request.retries >= NOTICE_MAX_RETRIES:
            logger.error("ownership_transfer_notice_gave_up", transfer_id=transfer_id, kind=kind, failed=len(failed))
        countdown = 60 * (self.request.retries + 1)
        # Replace args and kwargs: callers queue positionally, and Celery keeps request.args when args is omitted.
        raise self.retry(exc=last_error, countdown=countdown, args=(transfer_id, kind), kwargs={"only": failed})
    logger.info("ownership_transfer_notice_sent", transfer_id=transfer_id, kind=kind)


def _send_all(
    transfer: OrganizationOwnershipTransfer,
    kind: str,
    notice: NoticeKind,
    addresses: list[str],
    base_url: str,
    *,
    owner_gate: bool,
) -> tuple[list[str], Exception | None]:
    """Send to each address on its own. Return the failed addresses and the last error (the retry re-raises it).

    With ``owner_gate`` the first address is the previous owner: if that send fails, the others wait for the retry.
    """
    failed: list[str] = []
    last_error: Exception | None = None
    for index, address in enumerate(addresses):
        try:
            _send_one(transfer, kind, notice, address, base_url)
        except Exception as error:  # one bad address must not stop the others
            logger.exception("ownership_transfer_notice_send_failed", transfer_id=str(transfer.pk), kind=kind)
            if owner_gate and index == 0:
                return list(addresses), error
            failed.append(address)
            last_error = error
    return failed, last_error


def _render_restarted_end(transfer: OrganizationOwnershipTransfer, now: datetime) -> None:
    """Render the restarted end date when this warning restarts the cooling-off.

    ``stamp_accepted_notice`` stores the same date (same ``now``), so the email date and the cancel links cover the
    real window. Not saved here.
    """
    from events.service.organization_service import ownership_transfer_flow as flow

    if transfer.accepted_notice_sent_at is None and flow.warning_restarts_cooling_off(transfer, now):
        transfer.completes_at = now + flow.COOLING_OFF


def _send_one(
    transfer: OrganizationOwnershipTransfer, kind: str, notice: NoticeKind, address: str, base_url: str
) -> None:
    """Render and send one notice to one address, with a new single-use link when the step has one."""
    link_url = ""
    lifetime = _link_lifetime(transfer, notice.link) if notice.link is not None else timedelta(0)
    if notice.link is not None and lifetime > timedelta(0):
        raw = OwnershipTransferToken.issue(transfer, notice.link, lifetime)
        link_url = f"{base_url}{notice.link_path}?token={raw}"
    with translation.override(recipient_language(address)):
        values = _format_values(transfer)
        paragraphs = [str(p).format(**values) for p in notice.paragraphs]
        if kind in ("confirm", "completed"):
            paragraphs.insert(1, str(STAYS_STAFF if transfer.previous_owner_role == Role.STAY_STAFF else LEAVES))
        subject = str(notice.subject).format(**values)
        context = {
            "subject": subject,
            "paragraphs": paragraphs,
            "link_url": link_url,
            "link_label": str(notice.link_label) if notice.link_label else "",
        }
        body = render_plain_text("events/emails/ownership_transfer_notice.txt", context)
        html_body = render_to_string("events/emails/ownership_transfer_notice.html", context)
    send_email(to=address, subject=subject, body=body, html_body=html_body)


@shared_task(name="events.complete_due_ownership_transfers")
def complete_due_ownership_transfers() -> int:
    """Expire unanswered transfers and complete those whose cooling-off ended (beat, every 5 minutes).

    While ``FEATURE_ORGANIZATION_TRANSFER`` is off, only the integrations cleanup sweep runs (admin transfers).
    """
    from events.service.organization_service.ownership_transfer_flow import complete_due_transfers

    return complete_due_transfers()
