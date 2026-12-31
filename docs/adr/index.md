# Architecture Decision Records

Architecture Decision Records (ADRs) are lightweight documents that capture
significant architectural decisions made during the development of the Revel backend.
Each record describes the **context** that motivated the decision, the **decision**
itself, and its **consequences**.

We use the [MADR](https://adr.github.io/madr/) (Markdown Any Decision Records) format.

---

## Template

When adding a new ADR, use this template:

```markdown
# ADR-NNNN: Title

## Status

Accepted | Proposed | Deprecated | Superseded by [ADR-XXXX]

## Context

What is the issue motivating this decision?

## Decision

What is the change we're proposing or doing?

## Consequences

What becomes easier or harder because of this change?
```

---

## Index

| ADR | Title | Status |
|---|---|---|
| [ADR-0000](0000-no-async-orm.md) | Synchronous ORM Over Django Async ORM | Accepted |
| [ADR-0001](0001-hmac-caddy-over-s3.md) | HMAC-Signed URLs with Caddy Instead of S3/MinIO | Accepted |
| [ADR-0002](0002-hybrid-service-architecture.md) | Hybrid Service Architecture (Functions + Classes) | Accepted |
| [ADR-0003](0003-django-ninja-over-drf.md) | Django Ninja Over Django REST Framework | Accepted |
| [ADR-0004](0004-no-dependency-injection.md) | No Dependency Injection Container | Accepted |
| [ADR-0005](0005-django-lts-policy.md) | Django 5.2 LTS Policy | Accepted |
| [ADR-0006](0006-mo-files-in-git.md) | Compiled Translation Files (.mo) in Git | Superseded by [ADR-0011](0011-mo-files-built-not-committed.md) |
| [ADR-0007](0007-celery-exception-propagation.md) | Let Celery Exceptions Propagate | Accepted |
| [ADR-0008](0008-environment-feature-flags.md) | Environment-Based Feature Flags | Accepted (`FEATURE_GOOGLE_SSO` superseded by [ADR-0016](0016-oidc-relying-party.md)) |
| [ADR-0009](0009-referral-payout-bounded-contexts.md) | Referral Payout Bounded Contexts | Accepted |
| [ADR-0010](0010-dependency-compliance.md) | Dependency License & Vulnerability Checks | Accepted |
| [ADR-0011](0011-mo-files-built-not-committed.md) | Build Compiled Translations (.mo), Don't Commit Them | Accepted |
| [ADR-0012](0012-membership-subscriptions-offline-online-hybrid.md) | Hybrid OFFLINE/ONLINE Membership Subscriptions | Accepted |
| [ADR-0013](0013-stripe-connect-direct-charges-subscriptions.md) | Stripe Connect Direct Charges for Subscriptions | Accepted |
| [ADR-0014](0014-subscription-terminal-states-and-revival.md) | Terminal Subscription States with Bounded Revival | Accepted |
| [ADR-0015](0015-reactive-dunning-and-simple-history-audit.md) | Reactive Dunning + simple-history Audit for Subscriptions | Accepted |
| [ADR-0016](0016-oidc-relying-party.md) | Generic OIDC login, hand-rolled on PyJWT + httpx | Accepted |
| [ADR-0017](0017-platform-listings-provider-protocol.md) | Platform listings via a provider protocol | Accepted |
| [ADR-0018](0018-oauth-oidc-provider.md) | OAuth 2.1 / OIDC provider on django-oauth-toolkit | Accepted |
| [ADR-0019](0019-calendar-aligned-membership-plans.md) | Calendar-aligned membership plans | Accepted |
| [ADR-0020](0020-staff-originated-rows.md) | Staff-originated rows show only what staff supplied | Accepted |
| [ADR-0021](0021-post-deploy-tasks.md) | Post-deploy tasks with a run record | Accepted |
| [ADR-0022](0022-mcp-endpoint.md) | MCP endpoint by in-process dispatch to the REST API | Accepted |
| [ADR-0023](0023-sale-records-after-account-deletion.md) | Sale records after an account deletion | Accepted |

---

## Adding a New ADR

1. Determine the next sequential number (e.g., `0008`).
2. Create a new file: `docs/adr/NNNN-short-slug.md`.
3. Use the template above.
4. Set the status to **Proposed** until the team reviews it, then update to
   **Accepted**.
5. Add an entry to the index table in this file.

!!! info "When to Write an ADR"

    Write an ADR when a decision is **significant and hard to reverse**: choosing a
    framework, changing a core pattern, adopting a new tool, or deprecating an
    existing approach. Day-to-day implementation choices do not need ADRs.
