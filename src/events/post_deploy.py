"""Post-deploy tasks owned by the events app (#1508)."""

import hashlib
import io

from django.conf import settings
from django.core.management import call_command

from common.post_deploy import PostDeployTask, register

_PLACEHOLDER_SECRET_KEY = "sk_test_..."


def _webhook_url() -> str:
    return f"{settings.BASE_URL.rstrip('/')}/api/stripe/webhook"


def _sync_webhooks() -> str:
    """Sync the enabled event types of the Stripe webhook endpoints. Return the command's JSON output."""
    buf = io.StringIO()
    call_command("provision_stripe_webhooks", url=_webhook_url(), sync=True, format="json", stdout=buf)
    return buf.getvalue()


def _sync_webhooks_skip_reason() -> str | None:
    if not settings.STRIPE_SECRET_KEY or settings.STRIPE_SECRET_KEY == _PLACEHOLDER_SECRET_KEY:
        return "Stripe is not configured"
    # Local import: stripe_webhooks configures Stripe and imports notifications at import time, too heavy for ready().
    from events.service.stripe_webhooks import real_webhook_secrets

    if not real_webhook_secrets():
        return "Stripe is not configured (no webhook secret; endpoints were never provisioned)"
    if not _webhook_url().startswith("https://"):
        return "BASE_URL is not https"
    return None


def webhook_sync_task_id() -> str:
    """Return a task id derived from the canonical event lists.

    The id is the first 10 hex digits of a SHA-256 over the sorted lists, so it ignores list order. Any
    edit to ``PLATFORM_EVENTS`` or ``CONNECT_EVENTS`` gives a new id, and the runner syncs once per version.

    # ponytail: a list change that returns to an earlier version (A, then B, then A) reuses A's id, so the
    # runner skips it. Upgrade path: record the last applied lists. Fallback: ``provision_stripe_webhooks --sync``.
    """
    from events.management.commands.provision_stripe_webhooks import CONNECT_EVENTS, PLATFORM_EVENTS

    payload = ",".join(sorted(PLATFORM_EVENTS)) + "|" + ",".join(sorted(CONNECT_EVENTS))
    return f"stripe-webhook-sync-{hashlib.sha256(payload.encode()).hexdigest()[:10]}"


def _pin_organization_referrals() -> str:
    """Pin organizations that old containers created without a pin during the rollout (#1669)."""
    from accounts.models import Referral
    from events.models import Organization
    from events.utils.referral_pin import pin_unpinned_to_owner_referral

    count = pin_unpinned_to_owner_referral(Organization, Referral, exclude_transferred=True)
    return f"Pinned {count} organization(s) to their owner's referral."


def _backfill_organization_milestones() -> str:
    """Record the milestones that old containers skipped during the rollout (#1681)."""
    from events.models import Event, Organization, OrganizationMilestone
    from events.utils.milestone_backfill import backfill_organization_milestones

    count = backfill_organization_milestones(Organization, Event, OrganizationMilestone)
    return f"Checked {count} organization milestone(s); missing ones were added."


def register_post_deploy_tasks() -> None:
    """Register the events post-deploy tasks. Called from ``EventsConfig.ready``."""
    register(
        PostDeployTask(
            id="stripe-webhook-sync-1505",
            release="3.0.1",
            description="Sync Stripe webhook endpoints with the canonical event lists (refund.* events, #1505)",
            run=_sync_webhooks,
            skip_reason=_sync_webhooks_skip_reason,
        )
    )
    # Never remove or rename the 1505 task above: its DB row would orphan. This one re-syncs whenever the lists change.
    register(
        PostDeployTask(
            id=webhook_sync_task_id(),
            release="3.4.1",
            description="Sync Stripe webhook endpoints with the canonical event lists (once per list version, #1665)",
            run=_sync_webhooks,
            skip_reason=_sync_webhooks_skip_reason,
        )
    )
    # Runs after the web rollout, so no old container still creates organizations without a pin (#1669).
    register(
        PostDeployTask(
            id="pin-organization-referrals-1669",
            release="3.5.0",
            description="Pin organizations created during the rollout to their owner's referral (#1669)",
            run=_pin_organization_referrals,
        )
    )
    # Runs after the web rollout, so no old container still publishes events or connects Stripe without a milestone.
    register(
        PostDeployTask(
            id="backfill-organization-milestones-1681",
            release="3.6.0",
            description=(
                "Backfill organization milestones for events published and Stripe accounts connected "
                "during the rollout (#1681)"
            ),
            run=_backfill_organization_milestones,
        )
    )
