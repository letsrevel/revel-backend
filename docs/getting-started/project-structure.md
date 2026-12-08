# Project Structure

This page provides a map of the Revel backend codebase: where things live, why they are organized the way they are, and how the pieces fit together.

## Top-Level Directory

```
revel-backend/
├── src/                    # All application source code
│   ├── revel/              # Django project settings
│   ├── accounts/           # User management app
│   ├── events/             # Core event management app
│   ├── questionnaires/     # Dynamic questionnaires app
│   ├── notifications/      # Multi-channel notifications app
│   ├── polls/              # Organization-managed polls
│   ├── wallet/             # Apple Wallet and Google Wallet passes
│   ├── geo/                # Geolocation app
│   ├── telegram/           # Telegram bot app
│   ├── moderation/         # Content moderation / blocklists
│   ├── oauth/              # OAuth 2.0 / OIDC provider (ADR-0018)
│   ├── integrations/       # Third-party platform listings (ADR-0017)
│   ├── webhooks/           # Outbound webhooks
│   ├── mcp_server/         # MCP server at /mcp (organizer tools)
│   ├── api/                # Global API configuration
│   ├── common/             # Shared utilities
│   ├── locale/             # Translation catalogs (.po), one directory per language
│   ├── templates/          # Django templates (emails, invoices, reports, admin)
│   └── assets/             # Static brand assets
├── docs/                   # MkDocs documentation
├── pyproject.toml          # Dependencies and tool config
├── Makefile                # Development commands
├── compose.yaml            # Docker services (local dev)
└── uv.lock                 # Locked dependency versions
```

## Application Breakdown

### `revel/`: Django Project Core

The Django project package containing settings, root URL configuration, WSGI/ASGI entry points, and Celery app initialization.

Settings are modular, split across multiple files under `revel/settings/` by **feature domain**: `base.py`, `celery.py`, `cloudflare.py`, `email.py`, `features.py`, `integrations.py`, `llm.py`, `ninja.py`, `oauth.py`, `observability.py`, `sso.py`, `stripe.py`, `telegram.py`, `turnstile.py`, `unfold.py`, `wallet.py`, `webhooks.py`.

---

### `accounts/`: Users and Authentication

Handles everything related to users: registration, login, JWT token management, profile updates, and GDPR compliance (data export and deletion).

Key responsibilities:

- Custom user model (`RevelUser`)
- JWT authentication flow, including refresh-token rotation and revocation on logout (see [Auth & Sessions](../architecture/auth-sessions.md))
- User registration and profile management
- GDPR data export and account deletion
- Platform-wide banning (`GlobalBan`) by email, domain, or Telegram username

---

### `events/`: Organizations, Events, and Tickets

The largest and most central app. Manages the full lifecycle of events, from organization setup to ticket checkout and check-in.

Key responsibilities:

- **Organizations**: creation, membership, roles (Owner, Staff, Member)
- **Memberships**: paid membership subscriptions, plus an offline-paid join flow
- **Member register**: organizer-side record of members, day memberships and private organizer notes
- **Events**: creation, configuration, publishing; recurring event series; open-ended events
  (`is_open_ended`)
- **Schedule**: per-event schedule / timeline of sessions
- **Series passes**: passes that cover every event in a series
- **Seating**: venue layouts, seat holds and seated checkout
- **White-label**: organization custom domains
- **Ticket tiers**: pricing, capacity, payment methods (free, online, PWYC)
- **Tickets**: checkout, payment confirmation, check-in
- **Venues**: location management
- **Invitations**: invite-based access control
- **Waitlists**: passive queue plus the advanced batched-offer flow (see `service/waitlist_service.py`)
- **Blacklists**: organization-level email blocking
- **Discount codes**: organization-scoped percentage/fixed-amount discounts for ticket purchases
- **Followers**: user-to-organization following
- **Billing**: attendee invoicing (EN 16931 / Factur-X e-invoicing), revenue / VAT reporting and platform revenue
- **Exports**: async XLSX exports for attendee lists and questionnaire submissions

---

### `questionnaires/`: Dynamic Questionnaires

A flexible questionnaire system that can be attached to events for eligibility screening or data collection. Supports LLM-powered evaluation of open-ended responses.

Key responsibilities:

- Questionnaire and question modeling
- Answer submission and validation
- LLM-based evaluation of text answers

---

### `notifications/`: Multi-Channel Notifications

Delivers notifications to users across multiple channels: in-app, email, and Telegram.

Key responsibilities:

- Notification creation and delivery
- Channel routing (in-app, email, Telegram)
- User notification preferences

---

### `polls/`: Organization-Managed Polls

Lets organizations run polls for their members. Each `Poll` wraps a `Questionnaire` 1:1, reusing
the questionnaire engine for the questions and recording votes as questionnaire submissions.

Key responsibilities:

- Poll modeling (1:1 with a `Questionnaire`)
- Vote casting and tallying (votes are questionnaire submissions)
- Access gated by the `manage_polls` organization permission

---

### `oauth/`: OAuth 2.0 / OIDC Provider

Lets third-party apps sign in with Revel and call the API on a user's behalf. See [ADR-0018](../adr/0018-oauth-oidc-provider.md).

---

### `integrations/`: Platform Listings

Provider-protocol layer for mirroring events to external platforms (for example Eventbrite), with counts only and Revel as the source of truth. See [ADR-0017](../adr/0017-platform-listings-provider-protocol.md).

---

### `wallet/`: Apple Wallet and Google Wallet

Generates Apple Wallet passes (`.pkpass` files) and Google Wallet save links for tickets, series passes and membership cards. Each rail is enabled only when its credentials are configured.

---

### `geo/`: Geolocation

Provides geolocation features including city search, IP-based location detection, and geographic data management.

Key responsibilities:

- City data loading and search
- IP-to-location lookup
- PostGIS integration for spatial queries

---

### `telegram/`: Telegram Bot

A Telegram bot integration using **aiogram** for user interaction and notification delivery. Runs in **long-polling** mode.

Key responsibilities:

- Long-polling handler for Telegram updates
- Minimal FSM-based conversation management (preferences, broadcast)
- Account linking (Telegram user to Revel user via OTP)
- Notification delivery via Telegram

---

### `moderation/`: Content Moderation

Guards user-supplied content against offensive input. Its primary use is blocking offensive
food-item names (potluck) across multiple languages via a maintained blocklist.

Key responsibilities:

- Multi-language blocklist matching for user-supplied names
- Staff deletion of offending content

---

### `api/`: Global API Configuration

Houses API-wide concerns: the root API instance, global exception handlers, rate limiting configuration, and middleware.

---

### `common/`: Shared Utilities

A library of reusable components used across all apps.

Key contents:

- Base model classes (timestamped models, UUID primary keys)
- Authentication backends and helpers
- Custom admin site configuration
- Utility functions (race condition protection, etc.)
- Shared schema base classes

## The Controller / Service / Model Pattern

Each app follows a consistent internal structure that separates concerns into three layers. Larger apps (e.g., `events/`) use **directories** for each layer, while smaller apps (e.g., `wallet/`, `geo/`) use **single files** (e.g., `models.py` instead of `models/`).

```
app_name/
├── models(.py or /)    # Django models: data and schema
├── controllers(.py or /) # API endpoints: HTTP layer
├── service(.py or /)   # Business logic: orchestration
├── schema(.py or /)    # Request/response schemas (Django Ninja)
├── tasks.py            # Celery task definitions
├── admin.py            # Django admin registration
└── tests/              # Unit and integration tests
```

| Layer | Responsibility | Depends On |
|-------|---------------|------------|
| **Controllers** | Parse HTTP requests, call services, return responses | Services, Schemas |
| **Services** | Business logic, validation, orchestration | Models |
| **Models** | Data definition, database schema, querysets | Nothing |
| **Schemas** | Request/response serialization (Django Ninja) | Models (for `ModelSchema`) |

!!! tip "Where does business logic go?"
    Business logic belongs in the **service layer**, not in controllers or models.
    Controllers should be thin: validate input, call a service, return the result.
    Models should define data and relationships, not orchestrate workflows.

## Key Configuration Files

| File | Purpose |
|------|---------|
| `pyproject.toml` | Dependencies, ruff/mypy/pytest configuration |
| `Makefile` | All development commands and workflows |
| `uv.lock` | Locked dependency versions for reproducible installs |
| `src/revel/settings/` | Modular Django settings split by feature domain |
| `mkdocs.yml` | Documentation site configuration |

## Docker Compose Files

The project uses multiple Docker Compose files for different environments:

| File | Purpose | Services |
|------|---------|----------|
| `docker-compose-base.yml` | Shared service definitions | PostgreSQL/PostGIS, Redis, ClamAV (plus MinIO and Meilisearch for legacy/dev use) |
| `compose.yaml` | Local development | Extends Redis, PostgreSQL, ClamAV from base + adds Mailpit |
| `docker-compose-ci.yml` | Minimal test services (not used by GitHub Actions, which declares its own service containers; see [CI Pipeline](../contributing/ci-pipeline.md)) | PostgreSQL, Redis, ClamAV |
| `docker-compose-e2e.yml` | Frontend E2E overlay for `compose.yaml` (`make run-e2e`) | PgBouncer, Keycloak |
| `docker-compose-observability.yml` | Full stack including observability (**standalone**, not additive to `compose.yaml`) | Core services (PostgreSQL, Redis, ClamAV) + Loki, Tempo, Prometheus, Grafana, Pyroscope, Alloy, exporters |

!!! info "Extending compose files"
    `compose.yaml` and `docker-compose-ci.yml` both extend `docker-compose-base.yml`.
    For local development run `compose.yaml`; `docker-compose-e2e.yml` is layered on top of it for E2E.
