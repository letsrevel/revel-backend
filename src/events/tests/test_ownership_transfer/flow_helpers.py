"""Shared builders for the owner-driven ownership transfer flow tests (#1668)."""

import typing as t
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from datetime import timedelta
from unittest.mock import patch

import pyotp
from django.utils import timezone

from accounts.models import RevelUser
from events.models import Organization, OrganizationOwnershipTransfer, OwnershipTransferStatus

Status = OwnershipTransferStatus
Role = OrganizationOwnershipTransfer.PreviousOwnerRole
PASSWORD = "pw-flow-12345"
DELAY = "events.tasks.ownership_transfer.send_ownership_transfer_notice.delay"

CaptureOnCommit = Callable[..., AbstractContextManager[list[t.Callable[[], None]]]]


def make_user(model: type[RevelUser], name: str, **extra: t.Any) -> RevelUser:
    """A verified user with a usable password."""
    extra.setdefault("email_verified", True)
    return model.objects.create_user(
        username=f"{name}@example.com", email=f"{name}@example.com", password=PASSWORD, **extra
    )


def make_org(owner: RevelUser, slug: str = "flow-org", **extra: t.Any) -> Organization:
    """An organization owned by ``owner``."""
    return Organization.objects.create(name=f"Org {slug}", slug=slug, owner=owner, **extra)


def make_transfer(
    org: Organization, status: str, *, recipient_email: str = "tr_recipient@example.com", **fields: t.Any
) -> OrganizationOwnershipTransfer:
    """A transfer row in ``status`` with sensible defaults for that state."""
    now = timezone.now()
    owner = org.owner
    defaults: dict[str, t.Any] = {
        "organization": org,
        "status": status,
        "from_user": owner,
        "from_user_email": owner.email,
        "recipient_email": recipient_email,
        "previous_owner_role": Role.STAY_STAFF,
        "expires_at": now + timedelta(days=7),
    }
    if status in (Status.OFFERED, Status.ACCEPTED):
        defaults["offered_at"] = now
    if status == Status.ACCEPTED:
        defaults["accepted_at"] = now
        defaults["completes_at"] = now + timedelta(hours=48)
        defaults["accepted_notice_sent_at"] = now  # the cooling-off warning went out (completion needs it)
        defaults["expires_at"] = None
    defaults.update(fields)
    return OrganizationOwnershipTransfer.objects.create(**defaults)


def totp_code(user: RevelUser) -> str:
    """A currently valid TOTP code."""
    return pyotp.TOTP(user.totp_secret).now()


def wrong_totp_code(user: RevelUser) -> str:
    """A six digit code that is not the current one."""
    return f"{(int(totp_code(user)) + 1) % 1_000_000:06d}"


@contextmanager
def queued_notices(capture: CaptureOnCommit) -> Iterator[list[str]]:
    """Run on_commit callbacks inside the block; the yielded list holds the queued notice kinds afterwards."""
    kinds: list[str] = []
    with patch(DELAY) as delay, capture(execute=True):
        yield kinds
    kinds.extend(call.args[1] for call in delay.call_args_list)
