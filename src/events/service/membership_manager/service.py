"""MembershipEligibilityService — runs the membership gate stack."""

from __future__ import annotations

import contextlib
import dataclasses
import functools
import typing as t
import uuid

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.translation import gettext as _

from accounts.models import RevelUser
from common.models import SiteSettings
from common.utils import get_or_create_with_race_protection, update_or_create_with_race_protection
from events import suppression
from events.models import (
    MembershipRecord,
    MembershipSubscription,
    MembershipSubscriptionPlan,
    MembershipTier,
    Organization,
    OrganizationMember,
    OrganizationMembershipRequest,
)
from events.service import blacklist_service, member_register_service
from events.service.member_register_linking import notify_membership_granted
from events.utils.membership_access import is_eligible_member, is_eligible_status, is_own_tier_paid_start
from events.utils.subscription_payment import is_never_paid_offline
from notifications.enums import NotificationType
from notifications.signals import notification_requested
from questionnaires.models import QuestionnaireSubmission
from webhooks.service import org_events

from .enums import TERMINAL_REJECTION_CODES, MembershipNextStep, MembershipReasonCode, Reasons
from .gates import MEMBERSHIP_ELIGIBILITY_GATES, BaseMembershipEligibilityGate, FullProfileGate
from .notifications import notify_membership_joined, notify_membership_request_created
from .resolvers import resolve_membership_questionnaire
from .types import MembershipApplicationIneligibleError, MembershipEligibility

if t.TYPE_CHECKING:
    from events.models import Blacklist, WhitelistRequest


@dataclasses.dataclass(frozen=True)
class _BlacklistState:
    """Snapshot of a user's blacklist/whitelist standing for a given organization."""

    is_hard_blacklisted: bool
    fuzzy_matched_blacklist_entries: list["Blacklist"]
    is_whitelisted: bool
    whitelist_request: "WhitelistRequest | None"


class MembershipEligibilityService:
    """Per-request orchestrator that prefetches state and runs the gate chain."""

    def __init__(
        self,
        user: RevelUser,
        organization: Organization,
        tier: MembershipTier | None = None,
        plan: MembershipSubscriptionPlan | None = None,
    ) -> None:
        """Initialize the service, pre-fetching all required state.

        Subsequent gate checks rely on the prefetched attributes and the
        ``@cached_property`` blacklist state to avoid further database hits.
        Blacklist/whitelist data is computed lazily on first access — gates
        just read ``handler.is_hard_blacklisted`` etc. without priming.
        """
        self.user = user
        self.organization = organization
        self.tier = tier
        self.plan = plan

        # Owner/staff fast-path data.
        self.is_owner: bool = organization.owner_id == user.id
        self.staff_ids: set[uuid.UUID] = set(organization.staff_members.values_list("id", flat=True))

        # Memberships of this user in this org (any status), keyed by tier_id.
        self.user_memberships: dict[uuid.UUID | None, OrganizationMember] = {
            m.tier_id: m for m in OrganizationMember.objects.filter(organization=organization, user=user)
        }

        # Has user any non-terminal subscription in this org?
        self.has_non_terminal_subscription: bool = (
            MembershipSubscription.objects.filter(organization=organization, user=user)
            .exclude(status__in=MembershipSubscription.TERMINAL_STATUSES)
            .exists()
        )

        # Is the target tier monetized? A tier carrying at least one active
        # plan must not be granted via the free path (TierAvailabilityGate).
        self.tier_has_active_plan: bool = (
            tier is not None and MembershipSubscriptionPlan.objects.filter(tier=tier, is_active=True).exists()
        )

        # Existing applications for this (user, org), keyed by tier_id (None for tier-less).
        # Semantics: most-recent application per tier wins. The DISTINCT ON tier_id
        # bounds the result set to ONE row per tier (the newest, via the -created_at
        # secondary sort), so a long history of REJECTED/CANCELLED/COMPLETED rows
        # doesn't bloat the response. Gates that need terminal-state visibility
        # (notably ApplicationStatusGate) still see whatever the latest row is for
        # that tier — including REJECTED — which is the desired behavior.
        self.applications_by_tier: dict[uuid.UUID | None, OrganizationMembershipRequest] = {
            app.tier_id: app
            for app in (
                OrganizationMembershipRequest.objects.filter(organization=organization, user=user)
                .select_related("questionnaire_submission", "subscription")
                .order_by("tier_id", "-created_at")
                .distinct("tier_id")
            )
        }

        # Pre-resolve the applicable membership questionnaire and prefetch the
        # user's most-recent READY submission for it. Avoids an N+1 in the
        # questionnaire gate when this service is invoked per-row in list views.
        self.membership_questionnaire_oq = resolve_membership_questionnaire(organization, tier)
        self.latest_questionnaire_submission: QuestionnaireSubmission | None = None
        if self.membership_questionnaire_oq is not None:
            self.latest_questionnaire_submission = (
                QuestionnaireSubmission.objects.filter(
                    user=user,
                    questionnaire_id=self.membership_questionnaire_oq.questionnaire_id,
                    status=QuestionnaireSubmission.QuestionnaireSubmissionStatus.READY,
                )
                .select_related("evaluation")
                .order_by("-submitted_at")
                .first()
            )

        # Set by ManualApprovalGate when approval is required but there is no
        # application to wait on — see check_eligibility's final-allow shaping.
        self.approval_required_annotation: bool = False

        self._gates: list[BaseMembershipEligibilityGate] = [gate(self) for gate in MEMBERSHIP_ELIGIBILITY_GATES]

    @functools.cached_property
    def is_own_tier_paid_start(self) -> bool:
        """An ACTIVE member starts a PAID plan at their own tier: admission gates are skipped (#1518)."""
        return self.plan is not None and is_own_tier_paid_start(self.user, self.plan)

    @property
    def current_application(self) -> OrganizationMembershipRequest | None:
        """The user's existing application for the target tier, if any."""
        if self.tier is None:
            return self.applications_by_tier.get(None)
        return self.applications_by_tier.get(self.tier.pk)

    @functools.cached_property
    def questionnaire_attempt_count(self) -> int:
        """How many READY submissions the user has made for the resolved membership questionnaire.

        Counted lazily — only :class:`~.gates.MembershipQuestionnaireGate`'s
        rejected branch needs it, so list views (where every row builds a
        service) pay for this query only for users who actually failed an
        evaluation. Mirrors the queryset
        ``events.service.membership_questionnaire_service._validate_resubmission``
        counts against, so the gate and the submit endpoint agree on when the
        cap is hit.
        """
        if self.membership_questionnaire_oq is None:
            return 0
        return QuestionnaireSubmission.objects.filter(
            user=self.user,
            questionnaire_id=self.membership_questionnaire_oq.questionnaire_id,
            status=QuestionnaireSubmission.QuestionnaireSubmissionStatus.READY,
        ).count()

    @functools.cached_property
    def _blacklist_state(self) -> _BlacklistState:
        """Compute the user's blacklist/whitelist standing once, cache the result."""
        from events.service.blacklist_fuzzy import get_fuzzy_blacklist_matches
        from events.service.blacklist_service import check_user_hard_blacklisted
        from events.service.whitelist_service import (
            get_whitelist_request,
            is_user_whitelisted,
        )

        is_hard = check_user_hard_blacklisted(self.user, self.organization)
        if is_hard:
            return _BlacklistState(True, [], False, None)

        fuzzy_matches = get_fuzzy_blacklist_matches(self.user, self.organization)
        fuzzy_entries = [entry for entry, _score in fuzzy_matches]
        if not fuzzy_entries:
            return _BlacklistState(False, [], False, None)

        whitelisted = is_user_whitelisted(self.user, self.organization)
        request = None if whitelisted else get_whitelist_request(self.user, self.organization)
        return _BlacklistState(False, fuzzy_entries, whitelisted, request)

    @property
    def is_hard_blacklisted(self) -> bool:
        """True when the user is hard-blacklisted from the organization."""
        return self._blacklist_state.is_hard_blacklisted

    @property
    def fuzzy_matched_blacklist_entries(self) -> list["Blacklist"]:
        """Fuzzy-matched blacklist entries (empty when hard-blacklisted or no fuzzy hits)."""
        return self._blacklist_state.fuzzy_matched_blacklist_entries

    @property
    def is_whitelisted(self) -> bool:
        """True only when fuzzy-matched, not hard-blacklisted, and the user is on the whitelist."""
        return self._blacklist_state.is_whitelisted

    @property
    def whitelist_request(self) -> "WhitelistRequest | None":
        """Pending whitelist request, if any — None unless fuzzy-matched and not whitelisted."""
        return self._blacklist_state.whitelist_request

    def full_profile_block(self) -> MembershipEligibility | None:
        """Run :class:`FullProfileGate` alone, with all its exemptions.

        ``/apply`` calls it when the preview refuses: a recoverable block earlier in the chain (a pending whitelist
        request) stops the preview before the gate, and the PENDING row ``/apply`` would create is exempt later.
        """
        return FullProfileGate(self).check()

    def check_eligibility(self) -> MembershipEligibility:
        """Run the gate chain and return the first blocking/allowing verdict.

        When no gate short-circuits the result is ``allowed=True``, shaped by two
        special cases (both still allowed, so ``/apply`` and
        ``advance_application`` keep working):

        - A tier-less **and** plan-less PENDING application — the legacy
          staff-approval path that never auto-advances — carries
          ``next_step=WAIT_FOR_APPROVAL``, ``reason_code=REQUIRES_APPROVAL`` and
          its ``application_id``, so the FE stops rendering "Join" for a row
          that is actually under review (#788). Deliberately narrow: tier-bearing
          rows DO auto-complete in ``advance_application`` and must not claim to
          be waiting.
        - Otherwise, when :class:`~events.service.membership_manager.gates.ManualApprovalGate`
          flagged ``approval_required_annotation`` (approval required, nothing to
          wait on yet), the verdict carries ``reason_code=REQUIRES_APPROVAL``
          with no prose and no ``next_step`` — apply-able, but the FE can frame
          the Join CTA as "requires approval" (#787).

        Otherwise: plain ``allowed=True`` with no ``next_step``.
        """
        # Reset so repeated calls on one instance can't carry a stale annotation.
        self.approval_required_annotation = False
        for gate in self._gates:
            result = gate.check()
            if result is not None:
                return result

        extra: dict[str, t.Any] = {}
        app = self.current_application
        if (
            app is not None
            and app.status == OrganizationMembershipRequest.Status.PENDING
            and app.tier_id is None
            and app.plan_id is None
        ):
            extra = {
                "next_step": MembershipNextStep.WAIT_FOR_APPROVAL,
                "reason": _(Reasons.REQUIRES_APPROVAL),
                "reason_code": MembershipReasonCode.REQUIRES_APPROVAL,
                "application_id": app.pk,
            }
        elif self.approval_required_annotation:
            # No prose: "your application is awaiting staff approval" would be a
            # lie when no application exists. The code alone drives the FE.
            extra = {"reason_code": MembershipReasonCode.REQUIRES_APPROVAL}

        return MembershipEligibility(
            allowed=True,
            organization_id=self.organization.pk,
            tier_id=self.tier.pk if self.tier else None,
            plan_id=self.plan.pk if self.plan else None,
            **extra,
        )


def _notify_rejection(application: OrganizationMembershipRequest) -> None:
    """Queue the user-facing rejection notification for an auto-rejected application.

    Mirrors :func:`events.service.organization_service.reject_membership_request`
    so a system-driven rejection (terminal questionnaire failure observed on
    read) is not silent.
    """

    def send_rejection_notification() -> None:
        frontend_base_url = SiteSettings.get_solo().frontend_base_url
        notification_requested.send(
            sender=OrganizationMembershipRequest,
            user=application.user,
            notification_type=NotificationType.MEMBERSHIP_REQUEST_REJECTED,
            context={
                "organization_id": str(application.organization_id),
                "organization_name": application.organization.name,
                "frontend_url": f"{frontend_base_url}/organizations",
            },
        )

    transaction.on_commit(send_rejection_notification)


def advance_application(
    application: OrganizationMembershipRequest,
) -> tuple[OrganizationMembershipRequest, MembershipEligibility]:
    """Re-run eligibility for an existing application and advance its status.

    Called on every read so a PENDING application can transition to APPROVED or
    COMPLETED as soon as upstream conditions are met (questionnaire submitted,
    staff approved, etc.).

    Wrapped in a ``select_for_update`` transaction to make concurrent reads safe.
    The full prefetch runs inside the lock — that's ~4 short queries holding the
    OMR row lock, which we accept because the alternative (prefetching outside
    the lock then re-checking inside) opens a TOCTOU window.

    Returns a tuple of ``(application, eligibility)`` — the eligibility is the
    verdict that was just computed inside the gate run, so callers don't need to
    construct a second :class:`MembershipEligibilityService` to read it.
    For terminal applications (REJECTED / CANCELLED / COMPLETED) eligibility is
    a fresh verdict computed against the current state (still useful for the
    response payload), but no state mutation is performed.
    """
    # lazy: events.service.subscription imports this package (membership_manager) at import time.
    from events.service.subscription.offline import open_offline_subscription

    with transaction.atomic():
        # Re-fetch under lock so we never miss a concurrent update.
        # ``of=("self",)`` so FOR UPDATE locks only the OMR row — the nullable FK joins
        # below would otherwise trigger "FOR UPDATE cannot be applied to the nullable
        # side of an outer join" on Postgres.
        application = get_object_or_404(
            OrganizationMembershipRequest.objects.select_for_update(of=("self",)).select_related(
                "organization", "tier", "plan", "subscription", "questionnaire_submission", "user"
            ),
            pk=application.pk,
        )

        service = MembershipEligibilityService(
            user=application.user,
            organization=application.organization,
            tier=application.tier,
            plan=application.plan,
        )
        eligibility = service.check_eligibility()

        # Terminal states never advance — return the freshly-computed eligibility
        # for the response payload but do not mutate.
        if application.status in {
            OrganizationMembershipRequest.Status.REJECTED,
            OrganizationMembershipRequest.Status.CANCELLED,
            OrganizationMembershipRequest.Status.COMPLETED,
        }:
            return application, eligibility

        # Advance PENDING → APPROVED/COMPLETED when gates pass.
        if application.status == OrganizationMembershipRequest.Status.PENDING and eligibility.allowed:
            if eligibility.next_step == MembershipNextStep.ALREADY_MEMBER and application.tier_id is not None:
                # ALREADY_MEMBER (#1518): the user became an ACTIVE member after applying. The free tier switch
                # and a FREE plan are refused, so the row stays PENDING instead of switching the tier or
                # being stranded APPROVED. A plan-less row at the member's current tier is the exception:
                # completing it changes nothing (idempotent), as before.
                own = service.user_memberships.get(application.tier_id)
                if application.plan_id is None and own is not None and is_eligible_status(own.status):
                    _complete_free_application(application)
            elif application.plan_id is None and application.tier_id is not None:
                _complete_free_application(application, announce=True)
            elif application.plan is not None:
                if (
                    application.plan.payment_method == MembershipSubscriptionPlan.PaymentMethod.OFFLINE
                    and eligibility.next_step == MembershipNextStep.PROCEED_TO_PAYMENT
                ):
                    # Only on PROCEED_TO_PAYMENT: other allowing verdicts (ALREADY_MEMBER, privileged) must
                    # not mint a subscription or ask an existing member to pay.
                    # Opens the awaiting-payment subscription and links/approves the row; the verdict
                    # is recomputed so the caller sees WAIT_FOR_OFFLINE_PAYMENT, not allowed-with-no-step.
                    # Self-serve (approval is off): nobody accepted anything, so no "accepted" lead. Staff get the
                    # offline-joined notice from ``member_facing`` (no decision by staff yet); the gates above
                    # already require the plan to be on sale.
                    open_offline_subscription(
                        application.plan,
                        application.user,
                        application=application,
                        member_facing=True,
                        application_accepted=False,
                    )
                    eligibility = MembershipEligibilityService(
                        user=application.user,
                        organization=application.organization,
                        tier=application.tier,
                        plan=application.plan,
                    ).check_eligibility()
                else:
                    # Any other plan (ONLINE, or an OFFLINE plan whose verdict is not PROCEED_TO_PAYMENT):
                    # APPROVED, awaiting payment via /subscribe. The first payment settles the row COMPLETED:
                    # the Stripe activation for ONLINE, the recorded offline payment for OFFLINE.
                    application.status = OrganizationMembershipRequest.Status.APPROVED
                    application.save(update_fields=["status", "updated_at"])
            # else: tier-less, plan-less application → stays PENDING until staff approves
            # (legacy /membership-requests path).

        # Auto-reject only on the explicit terminal allowlist. A missing
        # next_step is a UX hint ("nothing for you to do right now"), NOT a
        # terminal signal: WHITELIST_PENDING, ORG_NOT_VISIBLE, MEMBERSHIP_PAUSED,
        # DUPLICATE_ACTIVE_SUBSCRIPTION etc. are all recoverable upstream states
        # and must leave the row PENDING so it can resume when they clear.
        if (
            application.status == OrganizationMembershipRequest.Status.PENDING
            and not eligibility.allowed
            and eligibility.reason_code in TERMINAL_REJECTION_CODES
        ):
            application.status = OrganizationMembershipRequest.Status.REJECTED
            application.save(update_fields=["status", "updated_at"])
            _notify_rejection(application)

        # Staff hear about the application once, when it starts to wait for their decision (#1818). Rows that
        # wait on the applicant, a questionnaire evaluation or a whitelist step are not there yet; rows that
        # complete or are approved by the system have their own notices. The marker is set under the row lock.
        if (
            application.status == OrganizationMembershipRequest.Status.PENDING
            and eligibility.next_step == MembershipNextStep.WAIT_FOR_APPROVAL
            and application.staff_notified_at is None
        ):
            application.staff_notified_at = timezone.now()
            application.save(update_fields=["staff_notified_at", "updated_at"])
            notify_membership_request_created(application)

        return application, eligibility


def advance_pending_applications(user: RevelUser, organization: Organization) -> bool:
    """Advance the user's PENDING applications to the organization (#1818).

    Call this when an event outside the applicant's own requests may move an application into the staff queue
    (a questionnaire evaluation is approved, a whitelist request is approved, an informational questionnaire is
    submitted). It sends the one request notice through :func:`advance_application`, so staff hear about it even
    if the applicant never reads again.

    Returns True when an application completed and joined a user who was not an active member before. That
    path sends the welcome notice, so a caller that also sends a result notice can skip it.
    """
    was_active = is_eligible_member(user, organization.pk)
    completed = False
    for pk in OrganizationMembershipRequest.objects.filter(
        user=user, organization=organization, status=OrganizationMembershipRequest.Status.PENDING
    ).values_list("pk", flat=True):
        try:
            application, _ = advance_application(OrganizationMembershipRequest(pk=pk))
        except MembershipApplicationIneligibleError, Http404:
            # The free completion refused this row (its own transaction rolled back), or the row was deleted after
            # the pks were read (the Django admin can delete a request). The user's other rows still advance.
            continue
        completed = completed or application.status == OrganizationMembershipRequest.Status.COMPLETED
    return completed and not was_active


def apply_for_membership(
    *,
    user: RevelUser,
    organization: Organization,
    tier: MembershipTier | None,
    notes: str | None,
    questionnaire_submission_id: uuid.UUID | None,
    plan: MembershipSubscriptionPlan | None = None,
) -> tuple[OrganizationMembershipRequest, MembershipEligibility]:
    """Create (or refresh) the user's membership application and advance state.

    Idempotent: when a PENDING application already exists for (user, org, tier),
    re-runs the gate stack against the existing row and may advance its status.
    Repoints an existing PENDING row to the ``questionnaire_submission_id`` given
    on re-POST when it differs from the recorded one (e.g. after a retake), and repoints ``plan`` when the
    re-POST targets a different plan of the same tier.

    The partial unique index ``unique_pending_application_per_user_org_tier``
    (status=PENDING) is the source of truth for "one PENDING per tier" —
    :func:`common.utils.get_or_create_with_race_protection` absorbs a
    concurrent insert (IntegrityError or full_clean's ValidationError) and
    fetches the winner. Terminal rows (REJECTED/CANCELLED/COMPLETED) are
    excluded by the partial constraint, so users CAN submit a fresh /apply
    after rejection (a new PENDING row is created and runs the gates from
    scratch).

    Note: HTTP-shaped pre-gate hard-blocks (e.g. raising 403/404 to avoid org
    enumeration) live in the controller. By the time we reach this function we
    assume the user is permitted to materialize an OMR row.

    Raises:
        django.core.exceptions.ValidationError: When ``questionnaire_submission_id``
            does not reference a READY submission owned by *user* for the
            questionnaire that actually gates this (organization, tier).
    """
    _validate_questionnaire_submission(
        user=user,
        organization=organization,
        tier=tier,
        questionnaire_submission_id=questionnaire_submission_id,
    )
    with transaction.atomic():
        application, created = get_or_create_with_race_protection(
            OrganizationMembershipRequest,
            Q(
                organization=organization,
                user=user,
                tier=tier,
                status=OrganizationMembershipRequest.Status.PENDING,
            ),
            {
                "organization": organization,
                "user": user,
                "tier": tier,
                "plan": plan,
                "status": OrganizationMembershipRequest.Status.PENDING,
                "message": notes or None,
                "questionnaire_submission_id": questionnaire_submission_id,
            },
        )
        if created:
            org_events.emit_membership_request_created(application)
        else:
            # Lock and re-check: a concurrent staff decision (or advance) may have closed
            # the row since it was fetched, and a terminal row must never be repointed.
            application = get_object_or_404(
                OrganizationMembershipRequest.objects.select_for_update(), pk=application.pk
            )
        if not created and application.status == OrganizationMembershipRequest.Status.PENDING:
            update_fields: list[str] = []
            # A re-POST with a (validated) different submission repoints the row, so a
            # retake that passes supersedes the stale rejected one.
            if questionnaire_submission_id and application.questionnaire_submission_id != questionnaire_submission_id:
                application.questionnaire_submission_id = questionnaire_submission_id
                update_fields.append("questionnaire_submission")
            # Re-POST with a different plan repoints the pending row; a plan-less
            # re-POST leaves the recorded plan alone (it's the polling idiom).
            if plan is not None and application.plan_id != plan.pk:
                application.plan = plan
                update_fields.append("plan")
            if update_fields:
                application.save(update_fields=[*update_fields, "updated_at"])

    application, eligibility = advance_application(application)
    return application, eligibility


def cancel_application(application: OrganizationMembershipRequest) -> OrganizationMembershipRequest:
    """Cancel one of the member's own applications.

    Only PENDING/APPROVED rows transition to CANCELLED; anything else is
    already terminal and is returned unchanged (idempotent). A linked never-paid offline
    subscription is cancelled first, which also releases the member held for it.
    """
    # Lock order is subscription -> application (as in record_payment, the sweep and cancel_subscription), so
    # read the link unlocked, lock that subscription first, then the application. A concurrent link/unlink
    # between the two reads rolls the savepoint back (releasing the locks) and retries with the new id.
    linked_id = _linked_subscription_id(application.pk)
    for attempt in range(_CANCEL_LOCK_ATTEMPTS):
        last_attempt = attempt == _CANCEL_LOCK_ATTEMPTS - 1
        try:
            with transaction.atomic():
                if linked_id is not None:
                    MembershipSubscription.objects.select_for_update(of=("self",)).filter(pk=linked_id).first()
                # Same row lock as advance_application: a concurrent advance cannot link a subscription after we read.
                locked = get_object_or_404(
                    OrganizationMembershipRequest.objects.select_for_update(of=("self",)).select_related(
                        "organization", "tier", "plan", "subscription"
                    ),
                    pk=application.pk,
                )
                if locked.subscription_id != linked_id and not last_attempt:
                    linked_id = locked.subscription_id
                    raise _RetryCancelLock
                return _cancel_locked_application(locked)
        except _RetryCancelLock:
            continue
    raise AssertionError("unreachable")  # pragma: no cover


_CANCEL_LOCK_ATTEMPTS: t.Final[int] = 3


class _RetryCancelLock(Exception):
    """Raised inside the savepoint to release its locks and retry in the subscription -> application order."""


def _linked_subscription_id(application_id: uuid.UUID) -> uuid.UUID | None:
    return (
        OrganizationMembershipRequest.objects.filter(pk=application_id)
        .values_list("subscription_id", flat=True)
        .first()
    )


def _cancel_locked_application(application: OrganizationMembershipRequest) -> OrganizationMembershipRequest:
    # lazy: the subscription services import this package.
    from events.service.subscription import lifecycle as subscription_lifecycle

    if application.status not in {
        OrganizationMembershipRequest.Status.PENDING,
        OrganizationMembershipRequest.Status.APPROVED,
    }:
        return application
    subscription = application.subscription
    if (
        subscription is not None
        # A row that moved to another owner or back to a register entry (#1874) is not this applicant's to cancel.
        and subscription.user_id == application.user_id
        and not subscription.is_terminal
        and is_never_paid_offline(subscription)
    ):
        subscription_lifecycle.cancel_subscription(subscription, immediate=True)
    application.status = OrganizationMembershipRequest.Status.CANCELLED
    application.save(update_fields=["status", "updated_at"])
    return application


def _validate_questionnaire_submission(
    *,
    user: RevelUser,
    organization: Organization,
    tier: MembershipTier | None,
    questionnaire_submission_id: uuid.UUID | None,
) -> None:
    """Reject a ``questionnaire_submission_id`` that cannot satisfy this application's gate.

    The id is persisted onto the OMR row as audit evidence ("this submission
    satisfied the questionnaire gate"), so it must reference a READY submission
    that (a) belongs to the caller, (b) targets the questionnaire resolved for
    this (organization, tier). The ownership filter doubles as an
    anti-enumeration measure: a nonexistent id and another user's id fail
    identically.
    """
    if questionnaire_submission_id is None:
        return

    questionnaire_oq = resolve_membership_questionnaire(organization, tier)
    is_valid = (
        questionnaire_oq is not None
        and QuestionnaireSubmission.objects.filter(
            pk=questionnaire_submission_id,
            user=user,
            questionnaire_id=questionnaire_oq.questionnaire_id,
            status=QuestionnaireSubmission.QuestionnaireSubmissionStatus.READY,
        ).exists()
    )
    if not is_valid:
        raise ValidationError(_("Invalid questionnaire submission."))


def _complete_free_application(application: OrganizationMembershipRequest, *, announce: bool = False) -> None:
    """Materialize the OrganizationMember for a free-path application and mark COMPLETED.

    With ``announce`` it sends one notice per party (#1807) when the person joined now (no ACTIVE row before):
    the applicant gets MEMBERSHIP_GRANTED, and staff get MEMBERSHIP_JOINED only on a first join (no member row
    at all before; a CANCELLED member coming back is a revival). When they joined, the
    post_save MEMBERSHIP_GRANTED is suppressed: this function sends the single notice.

    Precondition: ``application.tier_id`` must be set. Callers are responsible
    for routing tier-less applications through the staff-approval path instead.
    The ValueError below is a backstop against misuse.

    Defense-in-depth: refuse to clobber an OrganizationMember row if the user
    has any non-terminal :class:`MembershipSubscription` for this organization,
    if the user's existing membership is PAUSED, or if the user is BANNED or
    hard-blacklisted (parity with the staff path, #1856). The member row is
    locked (``select_for_update``) before these checks, so a concurrent staff
    pause that commits first is seen, not overwritten (#1845). The gate chain
    (:class:`AlreadyMemberGate`) is the primary line of defense, but it is NOT
    airtight here: :class:`PrivilegedAccessGate` allows owners/staff before it
    runs, so these guards are reachable and raise
    :class:`MembershipApplicationIneligibleError` (mapped to a 400 by the
    events exception handlers) rather than a bare error.
    """
    if application.tier_id is None:
        # Tier-less applications (legacy /membership-requests) must still go through staff approval —
        # they don't auto-complete. advance_application only routes tier-bearing rows here, so this
        # is a genuine programming-error backstop.
        raise ValueError("Cannot auto-complete tier-less free application; staff must assign a tier.")

    # (org, user) is unique on OrganizationMember, so look the row up WITHOUT a
    # tier filter — the update_or_create below writes that same row regardless
    # of the applied-for tier, and a tier-scoped check would let a paused
    # member self-un-pause by applying at a different tier. The row is locked
    # BEFORE the checks, so a staff pause that commits first is seen, not overwritten (#1845).
    # No subscription lock on purpose: the caller holds the application row lock, and the
    # subscription -> application order must not invert.
    existing = (
        OrganizationMember.objects.select_for_update(of=("self",))
        .filter(organization=application.organization, user=application.user)
        .first()
    )

    if (
        MembershipSubscription.objects.filter(organization=application.organization, user=application.user)
        .exclude(status__in=MembershipSubscription.TERMINAL_STATUSES)
        .exists()
    ):
        # The user has a paid (or otherwise non-terminal) subscription. Free
        # completion would silently overwrite the paying membership — refuse.
        raise MembershipApplicationIneligibleError(
            "Cannot auto-complete free application; user has a non-terminal subscription in this organization.",
            MembershipEligibility(
                allowed=False,
                organization_id=application.organization_id,
                tier_id=application.tier_id,
                reason=_(Reasons.DUPLICATE_ACTIVE_SUBSCRIPTION),
                reason_code=MembershipReasonCode.DUPLICATE_ACTIVE_SUBSCRIPTION,
                application_id=application.pk,
            ),
        )

    if existing is not None and existing.status == OrganizationMember.MembershipStatus.PAUSED:
        # PAUSED is admin/Stripe-imposed; user must not self-clear it via free apply.
        raise MembershipApplicationIneligibleError(
            "Cannot auto-complete free application; user's membership is paused.",
            MembershipEligibility(
                allowed=False,
                organization_id=application.organization_id,
                tier_id=application.tier_id,
                reason=_(Reasons.MEMBERSHIP_PAUSED),
                reason_code=MembershipReasonCode.MEMBERSHIP_PAUSED,
                application_id=application.pk,
            ),
        )

    if (
        existing is not None and existing.status == OrganizationMember.MembershipStatus.BANNED
    ) or blacklist_service.check_user_hard_blacklisted(application.user, application.organization):
        # PrivilegedAccessGate lets owners/staff through before BlacklistGate, so a banned or
        # blacklisted staff user would otherwise be silently set ACTIVE (un-banned) here (#1856).
        raise MembershipApplicationIneligibleError(
            "Cannot auto-complete free application; user is banned or blacklisted in this organization.",
            MembershipEligibility(
                allowed=False,
                organization_id=application.organization_id,
                tier_id=application.tier_id,
                reason=_(Reasons.BLACKLISTED),
                reason_code=MembershipReasonCode.BLACKLISTED,
                application_id=application.pk,
            ),
        )

    # ``existing`` is locked when the row exists. With no row the write result below decides a first join, so a
    # concurrent grant that created the row first is not announced twice.
    joined = announce and (existing is None or existing.status != OrganizationMember.MembershipStatus.ACTIVE)
    with (
        member_register_service.record_source(
            MembershipRecord.Source.APPLICATION, questionnaire_submission=application.questionnaire_submission
        ),
        suppression.suppress_membership_granted() if joined else contextlib.nullcontext(),
    ):
        member, created = update_or_create_with_race_protection(
            OrganizationMember,
            {"organization": application.organization, "user": application.user},
            {
                "tier": application.tier,
                "status": OrganizationMember.MembershipStatus.ACTIVE,
            },
        )
    application.status = OrganizationMembershipRequest.Status.COMPLETED
    application.save(update_fields=["status", "updated_at"])
    # Lost the create race: the winner's post_save already sent MEMBERSHIP_GRANTED, so this path announces nothing.
    # ponytail: if the winner was a held (AWAITING_PAYMENT) row, nobody is told; main behaved the same. The row lock
    # above covers only an existing row; a create race (no row yet) still relies on the race helper. Upgrade path:
    # an advisory lock on (org, user) before the read.
    if joined and (created or existing is not None):
        transaction.on_commit(lambda: notify_membership_granted(member))
        if created:
            notify_membership_joined(application, member)
