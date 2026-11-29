# Revel

**Revel is an open-source event management, ticketing and membership platform for communities, clubs, independent venues and independent artists.**

[![Release](https://img.shields.io/github/v/release/letsrevel/revel-backend?style=for-the-badge)](https://github.com/letsrevel/revel-backend/releases)
[![License](https://img.shields.io/badge/license-MIT-blue?style=for-the-badge)](./LICENSE)
[![Docs](https://img.shields.io/badge/docs-docs.letsrevel.io-blue?style=for-the-badge&logo=readthedocs&logoColor=white)](https://docs.letsrevel.io)
[![Discord](https://img.shields.io/badge/Discord-Join%20us-5865F2?style=for-the-badge&logo=discord&logoColor=white)](https://discord.gg/Rnwbzuvxvn)
[![Django](https://img.shields.io/badge/django-5.2_LTS-092E20.svg?logo=django&logoColor=white&style=for-the-badge)](https://docs.djangoproject.com/en/5.2/)

[![Python](https://img.shields.io/badge/python-3.14%2B-3776AB.svg?logo=python&logoColor=white)](https://www.python.org/downloads/)
[![Ruff](https://img.shields.io/badge/lint-ruff-46aef7?logo=ruff&logoColor=white)](https://docs.astral.sh/ruff/)
[![mypy strict](https://img.shields.io/badge/types-mypy-informational.svg)](https://mypy-lang.org/)
[![Test](https://github.com/letsrevel/revel-backend/actions/workflows/test.yaml/badge.svg)](https://github.com/letsrevel/revel-backend/actions/workflows/test.yaml)
[![codecov](https://codecov.io/gh/letsrevel/revel-backend/graph/badge.svg)](https://codecov.io/gh/letsrevel/revel-backend)
[![Build](https://github.com/letsrevel/revel-backend/actions/workflows/build.yaml/badge.svg)](https://github.com/letsrevel/revel-backend/actions/workflows/build.yaml)
[![Docs build](https://github.com/letsrevel/revel-backend/actions/workflows/docs.yaml/badge.svg)](https://github.com/letsrevel/revel-backend/actions/workflows/docs.yaml)
[![Bandit](https://github.com/letsrevel/revel-backend/actions/workflows/bandit.yaml/badge.svg)](https://github.com/letsrevel/revel-backend/actions/workflows/bandit.yaml)

<p align="center">
  <img src="docs/screenshots/2026-10/event-detail-page.png" alt="A Revel event page for a gig, with the cover photo, organizer, date and venue" width="800"/>
</p>

**Buyers pay the ticket price with no service fee on top.** Ticket money goes straight to the organizer's own Stripe account, and the code is MIT-licensed, so you can use the hosted version or run it on your own server.

## Who it's for

- **Venues, clubs and studios.** For gyms, yoga studios, choirs, comedy clubs, supper clubs and theaters, Revel runs recurring memberships, series passes, seat maps and the box office.
- **Artists selling their own shows.** Musicians, DJs and bands get ticketing with no promoter in between. The attendee export gives you every buyer's name and email. Tiers can be pay-what-you-can, presales can go to members or to holders of an invitation link before general sale, and a run of dates can be one event series.
- **Communities that vet who comes.** Revel was first built for queer collectives, kink clubs and activist groups, which is why attendee vetting, private guest lists and invitation-only events are part of the core.

This repository is the API and the main project page. The web app lives in [revel-frontend](https://github.com/letsrevel/revel-frontend) and the deployment in [infra](https://github.com/letsrevel/infra). If you find Revel useful, a star on this repo helps other people find it.

## Try it

**Demo:** [demo.letsrevel.io](https://demo.letsrevel.io). Pick a test account on the login page (password `password123`). Data resets every night at midnight CET. No real email is sent; outgoing mail shows up at [mailpit.letsrevel.io](https://mailpit.letsrevel.io). The demo API is browsable at [demo-api.letsrevel.io/api/docs](https://demo-api.letsrevel.io/api/docs).

**Hosted:** [letsrevel.io](https://letsrevel.io).

**Self-host:**

```bash
git clone https://github.com/letsrevel/infra && cd infra && ./setup.sh
```

You need a Linux server (x86-64, or arm64 on a best-effort basis), run as root or as a user in the `docker` group, with ports 80 and 443 open and DNS A records for two hostnames: one for the web app and one for the API, which defaults to `api.<your domain>`. Add a third for Grafana if you enable observability. The wizard offers to install Docker if it is missing, asks for your domains, email settings and which optional services to run, writes `.env` with generated secrets, pulls the prebuilt images and starts the stack. The slim tier needs 2 vCPU and 4 GB RAM, about €20/month (Hetzner CPX22, September 2026). The full tier, with observability and malware scanning, needs 8 vCPU and 32 GB RAM. Full guide: [docs.letsrevel.io/self-hosting](https://docs.letsrevel.io/self-hosting/).

## Fees and data

| | What the organizer pays |
|---|---|
| **Free events**, RSVPs and offline payments | Nothing |
| **Online payment** on letsrevel.io | 3% + €0.50 per order for standard EEA cards: [Stripe's](https://stripe.com/pricing) 1.5% + €0.25 plus Revel's 1.5% + €0.25 (plus VAT where Revel has to charge it). Non-EEA cards cost more on Stripe's side. Membership subscriptions: 1.5% to Revel with no fixed part, plus Stripe. |
| **Self-hosted** | Nothing to Revel. The code is MIT-licensed; you pay only your payment provider. |

The fixed part is charged once per order, not per ticket: four €20 tickets bought together cost €2.90 in total fees (3% of €80 plus €0.50).

Ticket money goes straight to the organizer's own Stripe account (Stripe Connect, direct charges), so Revel never holds it. The web app loads no third-party analytics or tracking scripts.

For comparison, from each vendor's published pricing (September 2026): [Eventbrite's US pricing page](https://www.eventbrite.com/organizer/pricing/) lists 3.7% + $1.79 per ticket plus 2.9% payment processing per order. [DICE's UK self-serve terms](https://support.dice.fm/article/758-mio-ticketing-terms-and-conditions-uk) list 8.5% + VAT (minimum £1) plus a 2.5% + VAT transaction fee. [Ticket Tailor](https://www.tickettailor.com/pricing) charges €0.70 per ticket + VAT, plus payment processing. [DICE's terms](https://support.dice.fm/article/758-mio-ticketing-terms-and-conditions-uk) (clause 12.3) make it an independent data controller of the attendee data alongside the organizer; [Eventbrite's privacy policy](https://www.eventbrite.com/help/en-us/articles/460838/eventbrite-privacy-policy/) says it may act as controller or processor.

### Compared with pretix and Hi.Events

Both are open source and self-hostable. Checked against each project's default branch, docs and pricing page on 2026-09-22:

| | Revel | pretix | Hi.Events |
|---|---|---|---|
| License | MIT | AGPL-3.0 with additional terms; "built using pretix" footer required | AGPL-3.0 with additional terms; "Powered by Hi.Events" footer required unless you buy a license |
| Recurring membership billing | Monthly or yearly plans through Stripe; offline and lifetime plans recorded by staff | Fixed-duration memberships; no recurring billing in core | None in the codebase |
| Screening before a ticket is issued | Questionnaires with automatic, manual or hybrid review | Manual approval per product | No approval step |
| Buyer-side EU VAT | VIES check of buyer VAT IDs, reverse charge where it applies, optional automatic attendee invoices | VIES check, reverse charge, automatic invoices | Invoices and manual tax rates; VIES and reverse charge apply only to Hi.Events' own fee |
| Seat maps in the free edition | Yes | Paid proprietary plugin | No |
| Apple Wallet | Built in | Official open-source plugin | No |
| Google Wallet | Built in | No (planned, not yet available) | No |
| Hosted platform fee | 1.5% + €0.25 **per order**, paid by the organizer | 2.5% of the net ticket price (max €15) **per ticket** | 1.25% + $0.60 **per ticket**, added to the buyer's price by default |

Platform fees are as each vendor publishes them. Payment processing (Stripe or another provider) comes on top for all three. Revel's fixed €0.25 is charged once per order however many tickets it holds; a per-ticket fixed fee grows with the order, so Hi.Events' $0.60 becomes $2.40 on four tickets.

<sub>Sources: pretix [license](https://github.com/pretix/pretix/blob/master/LICENSE), [hosted pricing](https://pretix.eu/about/en/pricing/), [self-hosted plugin pricing](https://pretix.eu/about/en/pricing/selfhosted) (seating), [memberships](https://docs.pretix.eu/guides/customer-accounts/), [Apple Wallet plugin](https://github.com/pretix/pretix-passbook), [Google Wallet status](https://github.com/pretix/pretix/discussions/4486). Hi.Events [license](https://github.com/HiEventsDev/hi.events/blob/develop/LICENCE), [attribution licensing](https://hi.events/licensing), [pricing](https://hi.events/pricing).</sub>

## Features

Everything below is on `main` and has a UI in the web app.

<details open>
<summary><strong>Ticketing</strong></summary>

- Multi-tier cart checkout through Stripe, with a guest checkout that needs no account.
- Tier types: fixed price, pay-what-you-can (with minimum and maximum), free, pay at the door and offline (cash or bank transfer, confirmed by staff).
- Tiers restricted to members, to specific membership tiers or to invitation-link holders. Sales windows, quantity caps, per-user limits and a pause switch.
- Discount codes: percentage or fixed, scoped to events, series or tiers, with usage limits and validity windows.
- QR tickets as PDF, Apple Wallet and Google Wallet passes. Staff check in by scanning the QR code.
- Waitlists with time-limited offers when spots free up, first come or in random order.
- Refunds: full or partial by the organizer, self-service cancellation under a per-tier refund policy and optional automatic refunds of online payments when an event is canceled.
- RSVP-only events, event series and recurring events.
- An embeddable event widget (it links through to Revel) and oEmbed. UTM tags from tagged links are stored on each ticket and broken down per event.

</details>

<details open>
<summary><strong>Memberships</strong></summary>

- Paid plans billed monthly or yearly through Stripe. Staff can also record plans paid in cash or by bank transfer, and plans can be free. Offline and free plans can be lifetime.
- Subscriptions can be paused, resumed, canceled and moved to another plan. Members get a Stripe billing portal and automatic renewal reminders.
- Membership tiers, each with its own application questionnaire.
- Members-only events and tiers. A weekly class for ten people is a members-only event with a plain RSVP.
- Series passes: one purchase covers every event in a series (a class pack, a course, a season), with an optional discount for each event already past.
- Membership cards in Apple Wallet, Google Wallet or as a PDF. A door scan verifies membership without checking anyone in.

</details>

<details>
<summary><strong>Screening and safety</strong></summary>

- Questionnaires gate who can get a ticket or join: multiple choice, free text, file upload, conditional questions and scoring. Free-text answers can be scored by an LLM you configure.
- Invitations that waive specific requirements (questionnaire, membership, purchase), shareable invitation links and requests to be invited.
- An organization blacklist by user, email, name or Telegram handle, with fuzzy matching.
- Private guest lists: hide the attendee count, the capacity or the list itself.
- Visibility per organization and per event, down to members-only or private.
- Two-factor login (TOTP), personal data export, account deletion and ClamAV scanning of uploads.

</details>

<details open>
<summary><strong>EU VAT and invoicing</strong></summary>

- VIES validation of organization and buyer VAT IDs, with a monthly re-check.
- Place-of-supply rules for tickets: physical events use the organizer's VAT rate; online events apply reverse charge for EU businesses in another country with a valid VAT ID.
- Attendee invoices issued on the organizer's behalf, automatically or as drafts for review, with credit notes. Off by default.
- VAT-inclusive prices with per-tier rates; net and VAT are stored on every payment.
- Revenue and VAT reports per event and per organization, as XLSX and PDF, optionally emailed monthly or quarterly.
- Monthly platform-fee invoices with sequential numbering, reverse-charged for EU businesses in another country.

</details>

<details>
<summary><strong>Venues and seating</strong></summary>

- A seat map designer: venues, sectors, individual seats, price categories and accessible seats.
- Buyers pick seats on an interactive map, or get the best available adjacent seats. Seats are held while the buyer checks out.
- A box office view for selling and reseating from the admin, with per-event seat overrides.

</details>

<details>
<summary><strong>Notifications</strong></summary>

- In-app, email and Telegram, with per-type and per-channel preferences and digests.
- Announcements to attendees, all members, specific membership tiers or staff, sent now or scheduled relative to the event.
- Event reminders. Ticket emails carry a calendar file. Followers of an organization or series hear about new public events.
- A Telegram bot for RSVPs, invitations and waitlist offers. Organizers can approve requests from the chat.

</details>

<details>
<summary><strong>Integrations</strong></summary>

- Stripe Connect (Standard accounts) for tickets, series passes and subscriptions.
- Apple Wallet and Google Wallet, each with your own issuer credentials.
- Eventbrite: publish Revel events there, sync sold counts and pause remote sales (needs Eventbrite app credentials).
- Sign in with any OpenID Connect provider: Google, Keycloak, Authentik and others.
- RSS feed and sitemaps for public events.

</details>

<details>
<summary><strong>Exports</strong></summary>

- Attendee lists as XLSX: name, email, pronouns, tier, ticket status, check-in, seat, payment and UTM tags.
- Questionnaire submissions as XLSX.
- Revenue and VAT reports (XLSX and PDF).
- A personal data export for every user.

</details>

<details>
<summary><strong>Languages</strong></summary>

The web app and the API are translated into English, German, Italian, French, Spanish and Portuguese. Invoice and report PDFs are English only.

</details>

<details>
<summary><strong>Also included</strong></summary>

Potluck coordination with dietary restrictions, polls and event discovery with distance sorting and a calendar view. A referral program shares platform fees with referrers.

</details>

## Screenshots

<table>
  <tr>
    <td align="center" width="50%">
      <img src="docs/screenshots/2026-10/ticket-tiers.png" alt="Ticket options for a gig" width="400"/>
      <br/>
      <em>Fixed-price and pay-what-you-can tiers in one cart</em>
    </td>
    <td align="center" width="50%">
      <img src="docs/screenshots/2026-10/membership-plans.png" alt="Membership plans" width="400"/>
      <br/>
      <em>Monthly and yearly membership plans</em>
    </td>
  </tr>
  <tr>
    <td align="center">
      <img src="docs/screenshots/2026-10/membership-card.png" alt="Membership card" width="400"/>
      <br/>
      <em>A membership card with Apple Wallet and Google Wallet buttons</em>
    </td>
    <td align="center">
      <img src="docs/screenshots/2026-10/series-pass.png" alt="Season pass" width="400"/>
      <br/>
      <em>A season pass for an event series</em>
    </td>
  </tr>
  <tr>
    <td align="center">
      <img src="docs/screenshots/2026-10/seat-selection.png" alt="Seat selection on a venue map" width="400"/>
      <br/>
      <em>Seat selection on a venue map</em>
    </td>
    <td align="center">
      <img src="docs/screenshots/2026-10/org-admin-memberships.png" alt="Subscriptions in the organization admin" width="400"/>
      <br/>
      <em>Subscriptions and recurring revenue in the organization admin</em>
    </td>
  </tr>
  <tr>
    <td align="center">
      <img src="docs/screenshots/2026-10/questionnaire-screening.png" alt="Application questionnaire for a rope workshop" width="400"/>
      <br/>
      <em>An application questionnaire for a rope workshop</em>
    </td>
    <td align="center">
      <img src="docs/screenshots/2026-10/financials.png" alt="Revenue and VAT reporting" width="400"/>
      <br/>
      <em>Ticket revenue and VAT per event, plus membership revenue</em>
    </td>
  </tr>
</table>

## Self-hosting

The [infra](https://github.com/letsrevel/infra) repo holds the Docker Compose stack and the `setup.sh` wizard shown above. You do not need to clone this repo or the frontend; the images come from `ghcr.io/letsrevel` and are multi-arch (`linux/amd64` and `linux/arm64`; the arm64 build is best-effort and may occasionally be missing for a release). The infra README lists what each tier runs and every Compose profile and feature flag.

Stripe, SMTP, Telegram, LLM screening, OpenID Connect login, Eventbrite and the wallet passes are all optional. Without SMTP the instance runs, but nobody receives verification or ticket emails. DNS, tiers, upgrades and troubleshooting: [docs.letsrevel.io/self-hosting](https://docs.letsrevel.io/self-hosting/).

## Local development

Prerequisites: `make`, Docker with Compose v2, [uv](https://docs.astral.sh/uv/getting-started/installation/) (it installs Python 3.14 if you do not have it) plus native libraries for GeoDjango (GDAL, GEOS), PDF rendering (Pango), translations (gettext) and MIME detection (libmagic):

```bash
brew install gdal pango gettext libmagic                                                                  # macOS
sudo apt install build-essential gdal-bin libgdal-dev libpango-1.0-0 libpangoft2-1.0-0 gettext libmagic1  # Debian/Ubuntu
```

```bash
git clone https://github.com/letsrevel/revel-backend.git
cd revel-backend
make setup   # first time only
make run     # every time after
```

`make setup` installs dependencies, copies `.env.example` to `.env` (overwriting any existing one), recreates the Docker services with `docker compose down -v`, migrates, seeds demo data and starts the server. Use `make run` after that. The dev database runs on tmpfs and is empty after a container restart; `make bootstrap` reseeds it. The services use ports 5432, 6379, 3310, 1025 and 8025, so stop any local PostgreSQL or Redis first.

Once running:

- API: http://localhost:8000, interactive docs at http://localhost:8000/api/docs
- Superuser: `admin@letsrevel.io` / `password`
- Mailpit (captured email): http://localhost:8025
- Code: `src/`, one Django app per domain (`events`, `accounts`, `questionnaires`, `notifications`, `wallet`, `telegram` and others)
- The web app: see [revel-frontend](https://github.com/letsrevel/revel-frontend)

The stack is Django 5.2 LTS, Django Ninja, PostgreSQL with PostGIS, Celery and Redis. Everything else (commands, project structure, Docker Compose files, observability, architecture, ADRs) is at [docs.letsrevel.io](https://docs.letsrevel.io). On macOS, if startup fails with `Could not find the GDAL library`, see [troubleshooting](docs/getting-started/troubleshooting.md#macos-could-not-find-the-gdal-library-homebrew-native-libs).

## Contributing

Read [CONTRIBUTING.md](CONTRIBUTING.md). Revel is built with AI assistance under a human-review workflow; if you contribute with AI, follow [AI_USAGE.md](AI_USAGE.md). Maintainers drive changes through [Gauntlet](https://github.com/letsrevel/gauntlet), an open-source Claude Code plugin for the implement, review, security and tech-debt loop, configured for this repo in [`.claude/review/`](.claude/review).

## Security

Report vulnerabilities privately through [GitHub security advisories](https://github.com/letsrevel/revel-backend/security/advisories/new), not in a public issue. CI runs bandit, `pip-audit`, license checks, `mypy --strict` and a 90% branch-coverage gate. Details in [SECURITY.md](SECURITY.md).

## License

MIT. See [LICENSE](LICENSE).

Revel uses the IP2Location LITE database for [IP geolocation](https://lite.ip2location.com) and the [World Cities Database](https://simplemaps.com/data/world-cities) from SimpleMaps under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/).

## Related repositories

- [revel-frontend](https://github.com/letsrevel/revel-frontend): the SvelteKit web app
- [infra](https://github.com/letsrevel/infra): Docker Compose deployment and the `setup.sh` wizard
- [.github](https://github.com/letsrevel/.github): the organization profile

<!-- coderabbit draft probe, do not merge -->
<!-- push 2 -->
