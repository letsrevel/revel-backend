# Membership Eligibility Pipeline

The membership-eligibility pipeline is the organization-level sibling of the [event eligibility pipeline](eligibility-pipeline.md). It determines whether a user can **join an organization** at a target membership tier (optionally on a paid plan) by running a sequence of checks called **gates**. Each gate evaluates one membership policy and can pass (return `None` to fall through), **block** (`allowed=False` with an actionable `next_step`), or — unlike the event pipeline — **allow** early (`allowed=True`, e.g. for owners or existing members).

The same gate stack powers two things:

1. **Previews** — `GET /join-eligibility` runs the gates with no side effects so the frontend can render the right join CTA.
2. **The application state machine** — every read of an application re-runs the gates and may advance its status ("advance on every read").

!!! danger "This is core business logic"
    Changes to this pipeline affect every user's ability to join organizations, and the
    "advance on read" state machine mutates `OrganizationMembershipRequest` rows. The
    `MembershipEligibilityService` is the single source of truth for membership-join
    decisions. Any modifications must be thoroughly tested and reviewed.

## Pipeline Overview

The pipeline consists of **11 gates** executed in strict order. The first gate to return a verdict (blocking *or* allowing) short-circuits the pipeline; no subsequent gates are evaluated.

```mermaid
flowchart TD
    Start([User wants to join org at tier/plan]) --> G1

    G1{"1. PrivilegedAccessGate<br/>Owner or Staff?"}
    G1 -->|"Yes"| Eligible([Eligible])
    G1 -->|"No"| G2

    G2{"2. OrgVisibilityGate<br/>Org visible via for_user()?"}
    G2 -->|"Yes"| G3
    G2 -->|"No"| Rejected1([Rejected: org_not_visible])

    G3{"3. BlacklistGate<br/>Blacklisted or fuzzy match?"}
    G3 -->|"Clear"| G4
    G3 -->|"Hard blacklisted"| Rejected2([Rejected: blacklisted])
    G3 -->|"Fuzzy match"| Rejected2b([Rejected: requires_verification])

    G4{"4. AlreadyMemberGate<br/>Existing membership / subscription?"}
    G4 -->|"ACTIVE at target tier"| Allowed1([Allowed: already_member])
    G4 -->|"PAUSED at any tier"| Rejected3([Rejected: membership_paused])
    G4 -->|"Free apply + live subscription"| Rejected3b([Rejected: duplicate_active_subscription])
    G4 -->|"No conflict"| G5

    G5{"5. AcceptRequestsGate<br/>Org accepts membership requests?"}
    G5 -->|"Yes"| G6
    G5 -->|"No"| Rejected4([Rejected: not_accepting_requests])

    G6{"6. TierAvailabilityGate<br/>Tier belongs to org? Plan active & on tier?"}
    G6 -->|"Yes"| G7
    G6 -->|"No"| Rejected5([Rejected: tier/plan_unavailable])
    G6 -->|"Free apply + tier has an active plan"| Rejected5b([Rejected: tier_requires_subscription])

    G7{"7. FullProfileGate<br/>Org requires a full profile?"}
    G7 -->|"Not required / complete / member /<br/>PENDING or APPROVED application / open subscription"| G8
    G7 -->|"Profile incomplete"| Rejected5c([Rejected: requires_full_profile → complete_profile])

    G8{"8. ApplicationStatusGate<br/>Latest application REJECTED?"}
    G8 -->|"No"| G9
    G8 -->|"Yes"| Rejected6([Rejected: application_rejected → reapply<br/>or the terminal questionnaire verdict])

    G9{"9. MembershipQuestionnaireGate<br/>Resolved questionnaire passed?"}
    G9 -->|"Passed / None required / Member exempt"| G10
    G9 -->|"Missing / Pending / Failed"| Rejected7([Rejected: questionnaire status])

    G10{"10. ManualApprovalGate<br/>Approval policy satisfied?"}
    G10 -->|"Not required / APPROVED / no application yet<br/>(annotates requires_approval)"| G11
    G10 -->|"PENDING application — awaiting staff"| Rejected8([Rejected: requires_approval])

    G11{"11. PaymentReadyGate<br/>Plan-bearing application?"}
    G11 -->|"No plan"| Eligible
    G11 -->|"Plan payable, approval satisfied"| Allowed2([Allowed: proceed_to_payment])
    G11 -->|"Never-paid OFFLINE subscription on this plan"| Rejected9b([Rejected: awaiting_offline_payment → wait_for_offline_payment])
    G11 -->|"Approval required, nothing on file"| Rejected9([Rejected: requires_approval → submit_application])
    G11 -->|"Not on sale / at cap /<br/>online but org not Stripe-ready / duplicate subscription"| Rejected10([Rejected: plan_unavailable ·<br/>org_not_stripe_connected · duplicate_active_subscription])

    style Eligible fill:#2e7d32,color:#fff
    style Allowed1 fill:#2e7d32,color:#fff
    style Rejected1 fill:#c62828,color:#fff
    style Rejected2 fill:#c62828,color:#fff
    style Rejected2b fill:#c62828,color:#fff
    style Rejected3 fill:#c62828,color:#fff
    style Rejected3b fill:#c62828,color:#fff
    style Rejected4 fill:#c62828,color:#fff
    style Rejected5 fill:#c62828,color:#fff
    style Rejected5b fill:#c62828,color:#fff
    style Rejected5c fill:#c62828,color:#fff
    style Rejected6 fill:#c62828,color:#fff
    style Rejected7 fill:#c62828,color:#fff
    style Rejected8 fill:#c62828,color:#fff
    style Rejected9 fill:#c62828,color:#fff
    style Rejected9b fill:#c62828,color:#fff
```

## Gate Details

### 1. PrivilegedAccessGate

The first gate provides a **fast path** for organization owners and staff: they are immediately granted access with `allowed=True`; no further gates are checked.

**Source:** `events/service/membership_manager/gates.py`: `PrivilegedAccessGate`

---

### 2. OrgVisibilityGate

The organization must be visible to the user via `Organization.objects.for_user()` (visibility rules, bans, hard blacklists). If not, blocks with reason `ORG_NOT_VISIBLE` and no `next_step`.

!!! note "Controllers convert this to a 404"
    The gate exists as a defense-in-depth layer; the `/join-eligibility` and `/apply`
    controllers additionally raise a plain **404** for invisible organizations *before*
    running the pipeline, so slug-guessing callers cannot enumerate private orgs
    (see [Endpoints](#endpoints)).

**Source:** `events/service/membership_manager/gates.py`: `OrgVisibilityGate`

---

### 3. BlacklistGate

Mirrors the event pipeline's blacklist semantics:

1. **Hard block**: definitively blacklisted (FK or hard identifier match). Blocks with reason `BLACKLISTED`, no `next_step`, no recourse. The event gate also hard-blocks a BANNED member; here `OrgVisibilityGate` blocks that person first.
2. **Soft block (fuzzy name match)**: routes through the whitelist verification flow:
    - Already **whitelisted** → gate passes.
    - Whitelist request **pending** → blocks with `next_step=WAIT_FOR_WHITELIST_APPROVAL` (recoverable — the application row stays `PENDING`).
    - Whitelist request **rejected** → blocks with no `next_step`.
    - **No request yet** → blocks with reason `REQUIRES_VERIFICATION` and `next_step=REQUIRES_INVITATION`; the frontend routes the user through the existing whitelist-request endpoint.

Blacklist/whitelist state is computed lazily on first access and cached for the service instance.

**Source:** `events/service/membership_manager/gates.py`: `BlacklistGate`

---

### 4. AlreadyMemberGate

Inspects the user's existing memberships and subscriptions in the organization:

- **Free-apply bypass guard**: when applying via the free path (`plan is None`) while holding any **non-terminal `MembershipSubscription`** in the org, blocks with `DUPLICATE_ACTIVE_SUBSCRIPTION` — a user must not clobber their paid membership through the free flow.
- **ACTIVE membership at the target tier** → *allows* early with `next_step=ALREADY_MEMBER` (the only allowing verdict that carries a `next_step`).
- **PAUSED membership at *any* tier** → blocks with `MEMBERSHIP_PAUSED` and no `next_step`. `OrganizationMember` is unique per (org, user), so a tier-scoped check would let a paused member un-pause themselves by applying at another tier. PAUSED is admin/Stripe-imposed; the user must contact the organization to resume.
- **Tier-less application** (`tier is None`, the legacy staff-approval path) from an already-ACTIVE member → *allows* with `ALREADY_MEMBER`, so such a row is not left `PENDING` for staff to approve and overwrite the member's tier.
- **Plan-bearing check from an ACTIVE member with no live subscription** (#1518) → *allows* with `ALREADY_MEMBER` when the plan is FREE (any tier). `POST /subscribe` refuses the same case with `already_member`, so `POST /apply` answers 409 and mints no application. A paid plan (ONLINE or OFFLINE) at any tier, including the member's own, is not refused: the member starts paying (this is how an imported or owner-added member begins to pay), and the gate falls through to the payment gates. A live subscription is any non-terminal one that is not PENDING, or a PENDING one on the requested plan. A PENDING subscription on another plan does not count as live: an ONLINE one is replaced by the new checkout, an OFFLINE one still blocks a new subscription. **Own-tier paid start:** when the plan is paid and the member's ACTIVE row is at the plan's own tier, the admission gates `AcceptRequestsGate`, `MembershipQuestionnaireGate` and `ManualApprovalGate` return no verdict (`handler.is_own_tier_paid_start`), because the member passed them once (same principle as a plan change). `TierAvailabilityGate`, `PaymentReadyGate` and the blacklist still apply. A paid plan at another tier keeps every gate. While the member holds only a PENDING subscription on that plan, the same-tier `ALREADY_MEMBER` short-circuit is also skipped, so `PaymentReadyGate` answers (`AWAITING_OFFLINE_PAYMENT`, or `DUPLICATE_ACTIVE_SUBSCRIPTION` for an ONLINE checkout that `/subscribe` resumes). **Owners and staff** pass `PrivilegedAccessGate` first and keep their own verdict, except that a FREE plan or a plan-less application that would switch an ACTIVE member's tier gets `ALREADY_MEMBER` there too: the rule reads the member row, not the role.
- **Plan-less (free) application that would switch an ACTIVE member with no live subscription to a different tier** (#1518) → *allows* with `ALREADY_MEMBER`, so `POST /apply` answers 409 `already_active_member` and creates no row, and `advance_application` leaves an existing `PENDING` row `PENDING`. A member with a live subscription keeps `DUPLICATE_ACTIVE_SUBSCRIPTION` (free-apply bypass guard, first).
- **ACTIVE membership at a different tier** (plan-bearing) falls through, so subsequent gates can re-gate tier upgrades.

**Source:** `events/service/membership_manager/gates.py`: `AlreadyMemberGate`

---

### 5. AcceptRequestsGate

The organization must have `accept_membership_requests=True`. Otherwise blocks with `NOT_ACCEPTING_REQUESTS` and `next_step=REQUIRES_INVITATION` (the user can still join via an organization invitation token).

**Source:** `events/service/membership_manager/gates.py`: `AcceptRequestsGate`

---

### 6. TierAvailabilityGate

Sanity-checks the target tier and (optional) plan:

- The tier must belong to this organization → otherwise `TIER_UNAVAILABLE`.
- **Free apply (`plan is None`) against a monetized tier** — one that carries at least one active subscription plan — blocks with `TIER_REQUIRES_SUBSCRIPTION`. A free `/apply` must not hand out a paid tier's benefits without payment; the user is directed to subscribe to a plan instead.
- When a plan **is** supplied: it must be `is_active` and belong to the target tier → otherwise `PLAN_UNAVAILABLE`. Plan-bearing applications fall through to `PaymentReadyGate`.
- **Temporary (day-membership) tiers** cannot be applied for and have no plans: the `/join-eligibility` and `/apply` controllers resolve tiers through `MembershipTier.objects.standard()`, so a temporary tier id is a 404 like an unknown one (see [Member Register & Day Memberships](member-register.md)).

**Source:** `events/service/membership_manager/gates.py`: `TierAvailabilityGate`

---

### 7. FullProfileGate

When the organization has `requires_full_profile=True` (#1853), blocks a person without a complete profile with reason `REQUIRES_FULL_PROFILE`, `next_step=COMPLETE_PROFILE` and a `missing_profile_fields` list (`profile_picture`, `pronouns`, `name`). The definition is the one the event [`FullProfileGate`](eligibility-pipeline.md#8-fullprofilegate) uses, through the shared helper `accounts.utils.profile.missing_profile_fields`.

The check runs only when someone joins. It does not apply to:

- a person with an ACTIVE membership at any tier of the organization;
- a person whose current application for the target tier is `PENDING` or `APPROVED` (it was filed before the rule applied);
- a person with an open (non-terminal) subscription on the target plan, for example one awaiting offline payment or an online checkout to resume, which may have no application row. An open subscription on another plan does not exempt a join at another tier;
- owners and staff, who pass `PrivilegedAccessGate` first;
- memberships that staff grant (approval, member register, personal invitations) and memberships that a payment activates.

The gate sits **before** `ApplicationStatusGate` on purpose. With a `REJECTED` latest row, `ApplicationStatusGate` offers `REAPPLY`. A fresh `POST /apply` would then create a `PENDING` row, which this gate exempts. Placed first, a rejected person with an incomplete profile sees `COMPLETE_PROFILE`, and `REAPPLY` after they complete it.

Join paths outside the gate chain call `require_full_profile_to_join` and answer with the same 400 eligibility body. Owners and staff are exempt there too:

- the legacy `POST /organizations/{slug}/membership-requests` (also used by the Telegram bot, which tells the person to complete the profile). An existing `PENDING` request keeps its 400 (`PendingMembershipRequestExistsError`);
- `POST /organizations/claim-invitation/{token}` for an open invitation link that grants membership only. A token that grants staff status and a personal invitation are not checked.

The same open link first calls `require_name_check_to_join`, which runs `BlacklistGate` of this chain for a person without a membership row. The reason and the `next_step` are the ones of the join eligibility response, and no use of the link is spent. After staff approve the verification request, the person can claim the link.

**Source:** `events/service/membership_manager/gates.py`: `FullProfileGate`, `require_full_profile_to_join`

---

### 8. ApplicationStatusGate

Blocks when the user's **most recent** application for this (org, tier) is `REJECTED`, with reason `APPLICATION_REJECTED` and `next_step=REAPPLY`.

`REJECTED` is terminal for the **row**, not for the user: a fresh `POST /apply` creates a new `PENDING` row (the partial unique constraint only forbids duplicate `PENDING` rows), and since this gate only inspects the *latest* application per tier, the new `PENDING` row supersedes the old `REJECTED` one and the gates evaluate the fresh attempt from scratch.

Before offering `REAPPLY` the gate **re-evaluates the questionnaire gate** (#9). If that returns a terminal verdict (`TERMINAL_REJECTION_CODES`, i.e. attempts exhausted), the gate returns that verdict with `next_step=None` and the application id instead: a fresh row would be auto-rejected (and re-notified) on its first read, an unbounded junk-row and notification loop. The `/apply` pre-gate then answers 403.

!!! info "Permanently blocking a user"
    Organizations that want to permanently keep someone out must **blacklist** them —
    rejecting an application only rejects that attempt.

**Source:** `events/service/membership_manager/gates.py`: `ApplicationStatusGate`

---

### 9. MembershipQuestionnaireGate

Enforces the **resolved membership questionnaire**: the tier-level `membership_questionnaire` override wins; otherwise the organization's `default_membership_questionnaire` applies; `NULL` on both means no questionnaire is required (see [Policy resolution](#policy-resolution-tier-overrides-org-defaults)).

Evaluation against the user's most recent `READY` submission:

- **`members_exempt=True`** grandfathers existing members: any ACTIVE membership at *any* tier in the org skips the questionnaire. Orgs that want to re-gate tier upgrades set `members_exempt=False`.
- **No submission** → blocks with `MEMBERSHIP_QUESTIONNAIRE_MISSING` and `next_step=SUBMIT_QUESTIONNAIRE` (+ `questionnaire_id`).
- **`requires_evaluation=False`** → a submission's mere existence passes the gate.
- **Evaluation missing or `PENDING_REVIEW`** → blocks with `MEMBERSHIP_QUESTIONNAIRE_PENDING` and `next_step=WAIT_FOR_QUESTIONNAIRE_EVALUATION`.
- **`APPROVED`** → passes, unless the approval is older than `max_submission_age` (then treated as missing → resubmit).
- **Rejected** → retake policy branches:
    - `can_retake_after` set and cooldown still running → `MEMBERSHIP_QUESTIONNAIRE_RETAKE_COOLDOWN` with `next_step=WAIT_TO_RETAKE_QUESTIONNAIRE` and `retry_on`.
    - Cooldown elapsed → treated as missing (resubmit).
    - No cooldown (`can_retake_after` is `NULL` or zero) → treated as missing (resubmit immediately), exactly like the admission path — see [Questionnaires → Retry mechanics](questionnaires.md#retry-mechanics). Only `max_attempts` caps retakes.
    - Attempts cap reached → **terminal failure** `MEMBERSHIP_QUESTIONNAIRE_ATTEMPTS_EXHAUSTED`, no `next_step`: whatever the cooldown says, the user can never satisfy the gate again.

`MEMBERSHIP_QUESTIONNAIRE_ATTEMPTS_EXHAUSTED` is the terminal reason code in `TERMINAL_REJECTION_CODES` (see [State machine](#application-state-machine)). `MEMBERSHIP_QUESTIONNAIRE_FAILED` remains in the enum and the allowlist for API compatibility but the gate no longer emits it.

**Source:** `events/service/membership_manager/gates.py`: `MembershipQuestionnaireGate`; the retake/staleness rules themselves in `questionnaires/utils/retake_policy.py` (shared with the submit endpoint).

#### Auto-join on approval (#1834)

When the evaluation of a membership questionnaire turns `APPROVED` (staff evaluation, automatic evaluation or an admin edit), the user joins at once if nothing is left to choose. All of these must hold:

- The tier is fixed: exactly one STANDARD tier resolves to the questionnaire (its override is the questionnaire, or it has no override and the questionnaire is the organization default). A tier that gets the questionnaire only through the organization default must also be the organization's one STANDARD tier. TEMPORARY tiers do not count.
- That tier has no active plan.
- `resolve_requires_membership_approval(org, tier)` is false.
- The user has no member row other than CANCELLED (ACTIVE, PAUSED, BANNED, held for payment) and no open subscription. The Join button still decides those cases as before. The check also covers owners and staff, who pass `PrivilegedAccessGate` before `AlreadyMemberGate`.
- The gate stack allows a plain free join (`allowed`, no `next_step`, no `reason_code`). A refused user (banned, blacklisted, paused, open subscription, already a member) gets no application row, no staff notice and no webhook.

The join is `apply_for_membership`, the same path as the Join button: same race protection, member-register source with the submission, `membership.request_created` webhook, `MEMBERSHIP_GRANTED` to the user and `MEMBERSHIP_JOINED` to staff on a first join only (#1807). If the user became a member between the pre-check and the join (their own Join, a poll, or staff), the auto-join rolls back its extra request row and webhook. It cannot tell whether that path sent a welcome, so the result notice goes out, and a race can give two notices. The join repeats the held-membership check inside its transaction. `_complete_free_application` locks the (org, user) member row before its checks, so a paused or banned row that another transaction committed first is refused, not overwritten (#1845); the Join button takes the same lock. Only the case with no member row yet (a create race) still relies on the race helper. If the join does not complete for another reason (for example, requests were closed after the pre-check), the auto-join rolls back everything it wrote: the request row, its webhook and the staff notice. A request row the user made earlier with their own Join stays as it was before the approval, and the result notice goes out. It runs in a robust `on_commit` callback that the `QuestionnaireEvaluation` post_save handler registers, so a failure is logged and never fails the evaluation. When the auto-join itself joined the user, the `QUESTIONNAIRE_EVALUATION_RESULT` notice is skipped: the welcome is the one notice. Otherwise the result notice goes out as before. A later `REJECTED` evaluation does not remove the membership, and approvals from before #1834 are not joined.

**Source:** `events/service/membership_manager/auto_join.py`; wiring in `notifications/signals/questionnaire.py` (`handle_questionnaire_evaluation`).

---

### 10. ManualApprovalGate

When the resolved manual-approval policy is on (tier-level `requires_membership_approval` override when not `NULL`, else org `default_requires_membership_approval`):

- **`APPROVED` application** → falls through (the staff decision is in).
- **`PENDING` application** → blocks with `REQUIRES_APPROVAL`, `next_step=WAIT_FOR_APPROVAL`, and the `application_id` to poll.
- **No application on file** (or only a terminal `CANCELLED`/`COMPLETED` one) → **falls through** so the user can actually apply. Blocking here soft-locked users who had never applied: the frontend rendered a disabled "application pending" state with no path to the Join CTA (#787). Instead the gate sets `handler.approval_required_annotation`, so `check_eligibility()`'s final *allowing* verdict carries `reason_code=REQUIRES_APPROVAL` with no prose and no `next_step` — the frontend can still say "joining goes through staff approval" while offering the Join CTA.

`REJECTED` never reaches this gate — `ApplicationStatusGate` blocks it first with `next_step=REAPPLY`.

!!! note "The fall-through is deliberate, not an `_allow`"
    A returned verdict short-circuits the chain, and `PaymentReadyGate` runs *after* this
    gate — so a plan-bearing check with no application must still fall through to reach
    gate #11's `requires_approval` → `submit_application` block (driven by the
    `approval_required_annotation` this fall-through sets).

**Source:** `events/service/membership_manager/gates.py`: `ManualApprovalGate`

---

### 11. PaymentReadyGate

The final pre-payment readiness check. A no-op when no plan is supplied. A plan-bearing check that survives every prior gate ends here in an **allowing** `PROCEED_TO_PAYMENT` verdict — `POST /subscribe` acts on it, opening Stripe Checkout for an ONLINE plan, activating a FREE one outright (null `checkout_url`), or opening the awaiting-payment subscription of an OFFLINE one (null `checkout_url`, PENDING subscription).

**OFFLINE plans** are joinable since v2.38.0: they skip the Stripe-connected requirement and otherwise follow the same checks. The membership starts when staff record the first payment (see [Offline join flow](membership-subscriptions.md#offline-join-flow)).

**FREE plans** (#832) are self-serve like ONLINE ones but involve no Stripe object at all, so `org_not_stripe_connected` doesn't apply to them. Everything else — sales status, cap, duplicate subscription, the approval annotation — is enforced identically. They keep the `proceed_to_payment` next step: the frontend calls the same `POST /subscribe`, which answers with a null `checkout_url` and an already-ACTIVE subscription. Before the gates, `POST /subscribe` refuses an ACTIVE member with no live subscription who picks a FREE plan: 400 `already_member`, the same body as the legacy membership request (#1518). `AlreadyMemberGate` reports `ALREADY_MEMBER` for that case too, so the preview does not offer a join that `/subscribe` refuses.

Blocks, in order:

| Condition | Reason code | next_step |
|---|---|---|
| OFFLINE plan and the caller already holds a never-paid (PENDING) subscription on it. Checked **first**, so the caller's own cap slot or a sales pause never hides it | `awaiting_offline_payment` | `wait_for_offline_payment` (+ `application_id` when the linked application is the current one) |
| Approval required but no application on file (`ManualApprovalGate`'s fall-through annotation), or (OFFLINE) the approved application's linked subscription is already terminal and approval is still required | `requires_approval` | `submit_application` — create the application first so staff have something to approve |
| Plan is ONLINE **and** org not Stripe-connected | `org_not_stripe_connected` | — |
| Plan `sales_status` ≠ OPEN, or at its `max_subscriptions` cap | `plan_unavailable` | — |
| Caller already holds a non-terminal subscription in the org | `duplicate_active_subscription` | — (`/subscribe` deliberately lets this one fall through to the subscription machinery, which resumes a pending checkout with a 409 instead of dead-ending) |

**Source:** `events/service/membership_manager/gates.py`: `PaymentReadyGate`

---

## Response Structure

Every check returns a `MembershipEligibility` object (a Pydantic `BaseModel`), serialized on the wire as `MembershipEligibilitySchema`:

```python
class MembershipEligibility(BaseModel):
    allowed: bool
    organization_id: uuid.UUID
    tier_id: uuid.UUID | None = None
    plan_id: uuid.UUID | None = None
    reason: str | None = None
    reason_code: ReasonCode | None = None  # stable machine-readable identifier
    next_step: MembershipNextStep | None = None
    questionnaire_id: uuid.UUID | None = None
    application_id: uuid.UUID | None = None
    retry_on: AwareDatetime | None = None
    missing_profile_fields: list[str] | None = None
```

| Field | Type | Description |
|---|---|---|
| `allowed` | `bool` | Whether the user can join (or already has joined) |
| `organization_id` | `UUID` | The organization being checked |
| `tier_id` | `UUID \| None` | Target tier, when one was supplied |
| `plan_id` | `UUID \| None` | Target plan, when one was supplied |
| `reason` | `str \| None` | Translated human-readable reason — for display only |
| `reason_code` | `ReasonCode \| None` | Stable machine-readable identifier mirroring `reason` (snake_case, never translated) — switch on this in clients |
| `next_step` | `MembershipNextStep \| None` | Suggested action to make progress |
| `questionnaire_id` | `UUID \| None` | The questionnaire to submit / being evaluated |
| `application_id` | `UUID \| None` | The application row to poll (injected by `/apply` and `GET /applications/{id}`) |
| `retry_on` | `AwareDatetime \| None` | When a failed questionnaire can be retaken |
| `missing_profile_fields` | `list[str] \| None` | With `complete_profile`: the profile fields to fill in (`profile_picture`, `pronouns`, `name`) |

!!! note
    Unlike the event pipeline, `allowed=True` can carry a `next_step`
    (`ALREADY_MEMBER` from `AlreadyMemberGate`) so the frontend can render
    "You're already a member" instead of a join CTA.

---

## MembershipNextStep Enum Values

All possible `MembershipNextStep` values and when they are returned:

| NextStep | Gate | When Suggested |
|---|---|---|
| `submit_questionnaire` | MembershipQuestionnaireGate | Questionnaire not submitted, expired, or retake cooldown elapsed |
| `wait_for_questionnaire_evaluation` | MembershipQuestionnaireGate | Submission awaiting evaluation |
| `wait_to_retake_questionnaire` | MembershipQuestionnaireGate | Failed questionnaire, retake cooldown running (`retry_on` set) |
| `wait_for_approval` | ManualApprovalGate | Manual-approval policy on, staff decision pending |
| `wait_for_whitelist_approval` | BlacklistGate | Fuzzy-matched, whitelist request pending |
| `requires_invitation` | BlacklistGate, AcceptRequestsGate | Verification needed, or org not accepting requests — join via invitation/whitelist flow |
| `submit_application` | PaymentReadyGate | Plan-bearing check on an approval-gated tier with no application on file — `POST /apply` first |
| `proceed_to_payment` | PaymentReadyGate | Plan-bearing check passed every gate (allowing verdict) — `POST /subscribe` opens Checkout (ONLINE), opens the awaiting-payment subscription (OFFLINE) or activates immediately (FREE); the latter two return a null `checkout_url` |
| `wait_for_offline_payment` | PaymentReadyGate | The caller has a never-paid OFFLINE subscription on this plan; the membership starts when the organization records the payment |
| `already_member` | AlreadyMemberGate | ACTIVE membership at the target tier, or an ACTIVE member with no live subscription picking a FREE plan, or applying plan-less for another tier (#1518) (allowing verdict). `POST /subscribe` refuses the FREE-plan case with 400 `already_member` |
| `complete_profile` | FullProfileGate | The organization requires a full profile and `missing_profile_fields` lists what is missing; `POST /apply` answers 400 with this body and creates no row |
| `reapply` | ApplicationStatusGate | Latest application was rejected; a fresh `POST /apply` starts over |

---

## Reason Codes

As in the event pipeline, reasons are emitted in two forms: `reason` (translated prose, display only) and `reason_code` (stable snake_case `ReasonCode` — switch on this). The `advance_application` state machine itself switches on `reason_code`.

| `ReasonCode` value | English message |
|---|---|
| `org_not_visible` | "This organization is not available." |
| `blacklisted` | "You are not allowed to join this organization." |
| `requires_verification` | "Additional verification required." |
| `whitelist_pending` | "Your verification request is pending approval." |
| `whitelist_rejected` | "Your verification request was rejected." |
| `already_active_member` | "You are already a member at this tier." |
| `not_accepting_requests` | "This organization is not accepting new members." |
| `tier_unavailable` | "The requested tier is not available." |
| `tier_requires_subscription` | "This tier requires a paid subscription. Subscribe to a plan to join." |
| `plan_unavailable` | "The requested plan is not available." |
| `application_rejected` | "Your application was rejected." |
| `requires_full_profile` | "Requires full profile." |
| `membership_questionnaire_missing` | "Membership questionnaire has not been filled." |
| `membership_questionnaire_pending` | "Waiting for questionnaire evaluation." |
| `membership_questionnaire_failed` | "Membership questionnaire evaluation was insufficient." (no longer emitted; kept for API compatibility) |
| `membership_questionnaire_retake_cooldown` | "Membership questionnaire evaluation was insufficient. You can try again later." |
| `membership_questionnaire_attempts_exhausted` | "You have reached the maximum number of attempts." |
| `requires_approval` | "Your application is awaiting staff approval." |
| `awaiting_offline_payment` | "Your membership starts once the organization confirms your payment." |
| `plan_not_online` | "This plan is not configured for online checkout." (no longer emitted since OFFLINE plans became joinable; kept for API and client compatibility) |
| `org_not_stripe_connected` | "This organization cannot accept online payments yet." |
| `duplicate_active_subscription` | "You already have an active subscription in this organization." |
| `membership_paused` | "Your membership at this tier is paused. Contact the organization to resume." |

---

## Application State Machine

Applications are `OrganizationMembershipRequest` rows with five statuses:

| Status | Meaning | Terminal? |
|---|---|---|
| `PENDING` | Gates still blocking on a recoverable condition, or awaiting staff | No |
| `APPROVED` | A **plan-bearing** application passed the gates (or was staff-approved); awaiting the member's payment — via `/subscribe` (ONLINE) or a payment recorded by staff (OFFLINE). Swept to `CANCELLED` after 30 unpaid days (`events.expire_stale_approved_applications`; the linked never-paid OFFLINE subscription is swept by `events.expire_unpaid_offline_subscriptions`) | No |
| `REJECTED` | Terminal questionnaire failure observed on read, or staff rejected | Yes |
| `CANCELLED` | User cancelled their own application | Yes |
| `COMPLETED` | Membership materialized (free path), or the first payment settled (Stripe activation / recorded offline payment) | Yes |

A **partial unique index** (`unique_pending_application_per_user_org_tier`, with `nulls_distinct=False`) enforces at most one `PENDING` application per `(organization, user, tier)` — including the tier-less (`NULL`) legacy case. Terminal rows are excluded, which is precisely what makes re-applying after rejection possible.

```mermaid
stateDiagram-v2
    [*] --> PENDING: POST /apply (idempotent get_or_create)

    PENDING --> PENDING: read — gates still blocking<br/>(recoverable reason)
    PENDING --> COMPLETED: read — gates pass, free path<br/>(tier set, no plan) → member materialized
    PENDING --> APPROVED: read — gates pass, plan-bearing<br/>/ staff approves plan app
    PENDING --> COMPLETED: staff approves free app<br/>(member materialized)
    PENDING --> REJECTED: terminal reason_code on read<br/>or staff rejects
    PENDING --> CANCELLED: user cancels
    APPROVED --> CANCELLED: user cancels
    APPROVED --> COMPLETED: Stripe activation or first recorded<br/>offline payment settles

    COMPLETED --> [*]
    REJECTED --> [*]
    CANCELLED --> [*]
```

### Advance on every read

`advance_application()` (`events/service/membership_manager/service.py`) is called by `POST /apply` and `GET /applications/{id}`. On each call it:

1. **Re-fetches the row under `select_for_update(of=("self",))`** so concurrent reads serialize. The full state prefetch runs *inside* the lock (a handful of short queries) — prefetching outside and re-checking inside would open a TOCTOU window. `of=("self",)` locks only the OMR row; the nullable FK joins would otherwise trip Postgres' "FOR UPDATE cannot be applied to the nullable side of an outer join".
2. **Runs the full gate chain** against current state.
3. **Terminal rows never advance** — `REJECTED` / `CANCELLED` / `COMPLETED` return a fresh eligibility verdict for the response payload but perform no mutation.
4. **`PENDING` + `allowed=True`** advances:
    - tier set, no plan → `_complete_free_application()`: `OrganizationMember` created/updated to `ACTIVE` at the tier, row → `COMPLETED`.
    - ONLINE plan set → row → `APPROVED` (awaiting payment via `/subscribe`; the Stripe activation settles it `COMPLETED`).
    - OFFLINE plan set and the verdict is `PROCEED_TO_PAYMENT` → `open_offline_subscription` opens the awaiting-payment subscription, links it to the row (`_link_and_approve`) and approves it; the verdict is recomputed so the caller sees `wait_for_offline_payment`. The first recorded payment settles the row `COMPLETED`. Nobody "accepted" anything here (approval is off), so the payment request omits the "accepted your application" lead.
    - tier-less and plan-less → stays `PENDING` (legacy path; staff assigns a tier at approval).
5. **`PENDING` + blocked** auto-rejects **only** when `reason_code` is in the explicit terminal allowlist:

```python
TERMINAL_REJECTION_CODES: t.Final[frozenset[MembershipReasonCode]] = frozenset(
    {
        # A user at the attempts cap can never satisfy the questionnaire gate again,
        # whatever the retake policy says — as terminal as an outright failure.
        MembershipReasonCode.MEMBERSHIP_QUESTIONNAIRE_ATTEMPTS_EXHAUSTED,
    }
)
```

!!! warning "A missing `next_step` is NOT a terminal signal"
    `WHITELIST_PENDING`, `ORG_NOT_VISIBLE`, `MEMBERSHIP_PAUSED`,
    `DUPLICATE_ACTIVE_SUBSCRIPTION`, etc. can all block with no user-facing next step,
    yet every one of them is recoverable upstream (staff whitelists the user, the org
    becomes visible again, ...). Auto-rejection therefore keys strictly off the
    `TERMINAL_REJECTION_CODES` allowlist — everything else leaves the row `PENDING` so
    it can resume when the condition clears. An auto-rejection also queues the same
    `MEMBERSHIP_REQUEST_REJECTED` notification a staff rejection would, so
    system-driven rejections are never silent.

### Free-path defense in depth

`_complete_free_application()` first locks the user's (org, user) member row (#1845). It then refuses to materialize a member when the user has any non-terminal `MembershipSubscription` in the org, when the member row (at any tier) is `PAUSED` or `BANNED`, or when the user is hard-blacklisted (#1856, reason `blacklisted`). Owners and staff pass `PrivilegedAccessGate` before `BlacklistGate`, so for them these guards are the only check. `AlreadyMemberGate` is the primary line of defense; these guards catch any future gate reordering that would bypass it.

### Staff approval

The staff list of membership requests adds `similar_blacklist_entries` (`id` and `name`) to each `PENDING` request. These are the blacklist entries without an account whose names are similar to the applicant's name. The list is empty for other statuses and for an applicant with an approved verification request. It informs only: staff can still approve the request.

`approve_membership_request()` (`events/service/organization_service/membership.py`) uses the application's pre-set tier, or requires the staff caller to pass one (tier-less legacy applications):

- **No plan** → row → `COMPLETED`, `OrganizationMember` created/updated `ACTIVE` at the tier, `MEMBERSHIP_REQUEST_APPROVED` notification on commit.
- **Plan-bearing ONLINE** → row → `APPROVED`; the member then calls `POST /subscribe`, which re-runs the gates, opens Stripe Checkout, and links the created subscription to the application (`application.subscription`). No membership is granted yet — `_ensure_active_member` mints it on the first Stripe activation and settles the application `COMPLETED` in the same funnel. The applicant gets `MEMBERSHIP_REQUEST_APPROVED` pointing at the org's membership page.
- **Plan-bearing OFFLINE** → `_approve_paid_application` calls `open_offline_subscription` (capacity/sales refusals raise 400 and leave the application `PENDING`), which links the new PENDING subscription and holds the member as `AWAITING_PAYMENT`; the row → `APPROVED`. The applicant is told by `MEMBERSHIP_PAYMENT_REQUESTED` instead of `MEMBERSHIP_REQUEST_APPROVED`, and the first payment staff record settles the row `COMPLETED`.

---

## Endpoints

All member-facing routes live on `MeMembershipApplicationsController` (`events/controllers/me_applications.py`); staff decisions on `OrganizationAdminMembershipRequestsController` (`events/controllers/organization_admin/membership_requests.py`, `manage_members` permission).

| Method & Path | Purpose |
|---|---|
| `GET /api/me/organizations/{slug}/join-eligibility?tier_id=&plan_id=` | Pure preview — runs the gates with **no side effects**; drives the join CTA |
| `POST /api/me/organizations/{slug}/apply` | Create or refresh an application; returns `201` with `{application, eligibility}`, `200` with the existing application while an offline payment is awaited, or `409` (see below) |
| `GET /api/me/applications/{id}` | Poll one application — **advances state on read** |
| `GET /api/me/applications` | Paginated list of the caller's applications across orgs |
| `POST /api/me/applications/{id}/cancel` | Cancel own `PENDING`/`APPROVED` application; idempotent on terminal rows |
| `GET /api/organization-admin/{slug}/membership-requests` | Staff: list applications (filterable by status) |
| `POST /api/organization-admin/{slug}/membership-requests/{id}/approve` | Staff: approve (optional `tier_id` for tier-less applications) |
| `POST /api/organization-admin/{slug}/membership-requests/{id}/reject` | Staff: reject → `REJECTED` + notification |

### Anti-enumeration: invisible orgs are 404s

Both `GET /join-eligibility` and `POST /apply` resolve the organization through `Organization.objects.for_user()` and raise a plain **404** when it is not visible to the caller. A `200` carrying `org_not_visible` (or a 403) would confirm the org's existence — and leak its UUID — to slug-guessing callers.

### `/apply` pre-gate hard blocks

`POST /apply` runs a **preview** of the gate chain *before* creating any row, and refuses with a `403` when the verdict is blocking with `next_step` in `{None, REQUIRES_INVITATION}`. This avoids:

- persisting `PENDING` rows for users with no in-app recourse (hard blacklist, org not accepting requests, tier/plan unavailable, terminal questionnaire failure),
- queueing noisy staff notifications for dead-end applications.

Recoverable blocks (questionnaire pending, manual approval, whitelist pending) **do** create the row — it is exactly the polling record that drives advance-on-read. A `REJECTED`-latest-row verdict carries `next_step=REAPPLY` and likewise passes the pre-gate: the fresh `PENDING` row supersedes the rejected one.

A `COMPLETE_PROFILE` verdict (#1853) answers **400** with the eligibility body (`MembershipApplicationIneligibleError`, the same shape `/subscribe` uses). No row is created and staff get no notice. A refusal from an earlier gate (a pending whitelist request) stops the preview before `FullProfileGate`, so for any refusing preview `/apply` also runs `FullProfileGate` alone (`MembershipEligibilityService.full_profile_block`), with all its exemptions. Otherwise the `PENDING` row it creates would be exempt, and a later whitelist approval would complete the join with an incomplete profile.

Additional `/apply` behavior:

- **409 `ApplyConflictSchema`** (`detail`, `reason_code`, `next_step`) when there is nothing to apply for: `reason_code=already_active_member` with `next_step=already_member` (an ACTIVE membership at the target tier; `ALREADY_MEMBER` is an allowing verdict, but a row would only be a junk `PENDING` application that blocks tier deletion), and `reason_code=awaiting_offline_payment` with `next_step=wait_for_offline_payment` when the caller holds an awaiting-payment subscription that no application is linked to. When a linked application exists the endpoint returns it with `200` instead, creating no new row and sending no staff notification.
- The application schema (`MembershipApplicationSchema`) carries the requested `plan` and the linked `subscription_status`; the staff request schema carries `plan`.

- **`plan_id`** (optional) makes it a paid application: the tier is derived from the plan when `tier_id` is omitted, the row records the target plan, and a re-`POST` with a different plan repoints the `PENDING` row.
- **Idempotent**: a re-`POST` while a `PENDING` row exists re-runs the gates against the existing row (and may advance it); a concurrent duplicate insert caught by the partial unique index fetches the winner instead of erroring.
- **`questionnaire_submission_id`** (optional) is persisted onto the row as audit evidence. It must reference a `READY` submission owned by the caller for the questionnaire that actually gates this (org, tier) — a nonexistent id and another user's id fail identically (anti-enumeration). A re-`POST` can attach a submission to a `PENDING` row that lacked one.

### Polling contract

The frontend flow after `POST /apply`:

```mermaid
sequenceDiagram
    actor User
    participant API as Controller
    participant MM as membership_manager
    participant DB as Database

    User->>API: POST /me/organizations/{slug}/apply
    API->>API: 404 if org invisible; 403 on hard-block preview
    API->>MM: apply_for_membership(...)
    MM->>DB: get_or_create PENDING (partial unique index)
    MM->>DB: SELECT ... FOR UPDATE (advance_application)
    MM->>MM: run 10 gates
    MM->>DB: maybe advance PENDING → APPROVED/COMPLETED/REJECTED
    MM-->>API: (application, eligibility)
    API-->>User: 201 {application, eligibility(application_id)}

    loop until terminal or allowed
        User->>API: GET /me/applications/{id}
        API->>MM: advance_application(app)
        MM-->>API: (application, eligibility)
        API-->>User: 200 {application, eligibility}
    end
```

`eligibility.next_step` tells the user what to do (submit the questionnaire, wait for staff, ...); `application.status` tells them where the row stands. Both are returned together on every poll.

---

## Policy Resolution: Tier Overrides, Org Defaults

Two membership policies can be set at the organization level and overridden per tier (`events/service/membership_manager/resolvers.py`):

| Policy | Org field | Tier override | Resolution |
|---|---|---|---|
| Membership questionnaire | `Organization.default_membership_questionnaire` | `MembershipTier.membership_questionnaire` | Tier FK wins when set; `NULL` on both → no questionnaire |
| Manual approval | `Organization.default_requires_membership_approval` | `MembershipTier.requires_membership_approval` (nullable boolean) | Tier value wins when **not `NULL`**; `NULL` → inherit org default |

Model-level `clean()` validation guarantees the questionnaire FK belongs to the same organization and is of type `MEMBERSHIP`.

### Tier gates and subscription plans coexist (Phase 2)

`POST /subscribe` runs the full gate stack before opening Stripe Checkout, so a tier can be gated (questionnaire and/or manual approval) **and** monetized, and both are enforced. The Phase-1 mutual-exclusion guards (`_assert_tier_ungated` / `_assert_tier_not_monetized`) are gone; enabling a gate on a monetized tier and putting a plan on a gated tier are both ordinary mutations now.

Deliberate boundaries of the unified pipeline:

- **`change-plan` and `revive` are not re-gated.** Both act on someone who already passed the gates once (an existing member switching plans, a lapsed member reviving within the revival window). Re-running questionnaire/approval on them would let a config change retroactively lock out standing members; an organizer who wants a lapsed member re-vetted can reject the revival path by archiving the plan.
- **Org-wide defaults now apply to paid tiers.** `default_requires_membership_approval` / `default_membership_questionnaire` fold into the resolved policy exactly as on free tiers. **Deploy note:** any pre-existing org that combines an org default with active plans becomes gated on its paid tiers at deploy — audit with:

  ```sql
  SELECT o.slug FROM events_organization o
  WHERE (o.default_membership_questionnaire_id IS NOT NULL OR o.default_requires_membership_approval)
  AND EXISTS (SELECT 1 FROM events_membershipsubscriptionplan p
              JOIN events_membershiptier t ON p.tier_id = t.id
              WHERE t.organization_id = o.id AND p.is_active);
  ```

- **`TIER_REQUIRES_SUBSCRIPTION` still blocks the *free* path on a monetized tier** (gate #6): the verdict means "join by subscribing"; the public tier listing (`GET /organizations/{slug}/membership-tiers`, #830) gives the frontend the plans to offer.
- **Approved-but-unpaid applications expire.** The daily beat `events.expire_stale_approved_applications` cancels plan-bearing `APPROVED` rows older than 30 days with no live linked subscription, so the staff board doesn't accumulate applicants who never paid.

---

## Architecture

### MembershipEligibilityService

The `MembershipEligibilityService` class (`events/service/membership_manager/service.py`) is the orchestrator, mirroring the event pipeline's `EligibilityService`:

1. **Prefetches state in `__init__`**: owner/staff ids, all memberships keyed by tier, the existence of any non-terminal subscription, the **latest application per tier** (`DISTINCT ON (tier_id)` ordered by `-created_at`, so a long history of terminal rows never bloats the query), and the resolved questionnaire plus the user's latest `READY` submission.
2. **Blacklist state is lazy**: computed on first property access via a `@cached_property`, so previews that short-circuit earlier (owner, invisible org) never pay for fuzzy matching.
3. **Instantiates the 10 gates** in order and runs them sequentially in `check_eligibility()`; the first non-`None` verdict wins.

```python
def check_eligibility(self) -> MembershipEligibility:
    for gate in self._gates:
        result = gate.check()
        if result is not None:
            return result
    return MembershipEligibility(allowed=True, organization_id=..., tier_id=..., plan_id=...)
```

### Relationship to the event pipeline

| | Event pipeline | Membership pipeline |
|---|---|---|
| Question | "Can this user attend this event?" | "Can this user join this org at this tier/plan?" |
| Gates | 11 | 10 |
| Allowing short-circuits | Owner/staff only | Owner/staff, and `ALREADY_MEMBER` |
| Waivers | Invitation waiver flags | None — invitations bypass the pipeline entirely (org tokens grant membership directly) |
| Side effects | None (transactional ops in `EventManager`) | `advance_application` mutates the application row on read |
| Result type | `EventUserEligibility` | `MembershipEligibility` |

The event pipeline's `MembershipGate` (gate 7 there) is a *consumer* of this pipeline's output: `next_step=BECOME_MEMBER` on an event sends the user into this membership flow.

---

## Cross-references

- [Membership Subscriptions](membership-subscriptions.md) — plans, ONLINE/OFFLINE billing, dunning, revival; the paid-membership machinery this pipeline hands off to at `PROCEED_TO_PAYMENT`.
- [Eligibility Pipeline](eligibility-pipeline.md) — the event-level sibling this document mirrors.
- [Questionnaires](questionnaires.md) — evaluation modes behind `MembershipQuestionnaireGate`.
- [Permissions & Roles](permissions.md) — the `manage_members` permission gating staff decisions.
