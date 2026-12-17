# ADR-0022: MCP endpoint by in-process dispatch to the REST API

## Status

Accepted (2026-12-07)

## Context

[ADR-0018](0018-oauth-oidc-provider.md) built an OAuth 2.1 / OIDC provider so that MCP hosts
(Claude, ChatGPT, MCP Inspector) can act for a user with a scoped app token. Issue #1750 adds the
MCP server itself. The owner's goal is "event organisation 360°": an organizer asks an assistant
to set up the organization, venues, events, ticket tiers, series, passes, discount codes,
questionnaire definitions and membership plans.

The REST API already decides who may do what, and that logic is spread over many places: auth
classes with per-route overrides, stacked `RequireScope`s, `scope_allows` inside handlers,
redactions for app tokens inside handlers (for example the private note on check-in), and
queryset visibility. A CI suite (`oauth/tests/test_scope_coverage.py`) guards the controller
layer.

Constraints: sync only ([ADR-0000](0000-no-async-orm.md)), so the async `mcp` SDK is out. The
server must be on the `OAUTH_ISSUER` origin (ADR-0018). The endpoint ships ON by default.

## Decision

1. **`POST /mcp`** is a plain sync Django view: stateless JSON-RPC 2.0, MCP protocol
   2025-06-18, streamable HTTP with plain JSON responses. It has no SSE and no sessions, and
   `Mcp-Session-Id` is ignored. One message per request: the 2025-06-18 revision removed
   batching, and a single message also keeps one tool call per `ATOMIC_REQUESTS` transaction.
   Methods: `initialize`, `ping`, `tools/list`, `tools/call`. Notifications get `202`.
2. **Each tool is one existing REST route.** A static table (`src/mcp_server/catalog/`) maps a tool
   name to a `url_name`. `tools/call` builds a fresh `WSGIRequest` and calls the resolved ninja view
   in process (`mcp_server/dispatch.py`). The route's auth class, scopes, permissions, throttles,
   validation and response schema therefore apply unchanged. The tool's `inputSchema` is generated
   from the route's OpenAPI operation. A client never supplies a path.
   The catalog also has public reads (events, series, organizations and reference data, called without the token)
   and finance aggregates (counts and sums only).
3. **Only app tokens.** `/mcp` accepts only a DOT access token (`OAuthPrincipal`). A session JWT
   (no scopes, no consent, no per-app revocation) and an impersonation JWT get `401`. An
   impersonated session cannot get an app token either, because consent is `NotImpersonated`.
4. **One auth seam.** DOT checks a resource-bound token by prefix-matching its audience against the
   request URI. A token bound to `{ISSUER}/mcp` would therefore fail on the sub-request's
   `/api/...` path. The audience is checked once, on the real `/mcp` request. The dispatcher then
   sets a Python attribute (`_mcp_dispatch_token`) on the request object it builds, and
   `ScopedJWTAuth._authenticate_app_token` skips only `verify_request` for that token. All other
   checks still run: active user, usable app, DCR scope, verified email, staff refusal. Headers,
   query parameters and the WSGI environ cannot set the attribute.
5. **Discovery.** `/.well-known/oauth-protected-resource/mcp` (RFC 9728 §3.1) publishes
   `resource = {OAUTH_ISSUER}/mcp`. The `401` on `/mcp` points at it. A token bound to `.../mcp`
   is refused on the REST API, which limits a connected host to the tool set. Client
   registration is DCR only. CIMD is not advertised, so Claude falls back to DCR, and ChatGPT
   supports DCR.
6. **Hard rules (owner, 2026-12-07).**
   - No tool returns data about attendees or other people, or the organization's financial
     identity. Each tool lists fields to drop, and every tool drops keys that start with
     `billing_`, `vat_`, `tax_` or `stripe_`, except the pricing facts in `KEEP_KEYS`
     (`mcp_server/catalog/base.py`: `vat_rate`, `vat_country_mismatch`;
     #1756). `vat_id` and the billing fields stay dropped. `vat_exemption_reason` is kept on the ticket tier
     tools only (the per-tool `keep` of `Tool`, #1762). It stays dropped on every other tool (the organization one). `test_catalog_guards.py` walks every tool's
     output schema (and its preview route's) and fails on any person or financial field.
     Routes that exist to show people (tickets, RSVPs, invitations, waitlist, members, check-in,
     holders) are not tools.
   - No questionnaire evaluation: no submissions, answers, scores, evaluation, or application
     approval. Questionnaire definitions are allowed.
7. **Guardrails for writes (prompt injection).**
   - A tool that notifies people, makes something public, or starts sales has a `confirm`
     argument. Without `confirm: true`, the tool returns a preview and does nothing. Examples:
     publish, unpublish, close or cancel an event; event edits that notify participants;
     recurring auto-publish; tiers, passes and plans that go on sale; releasing blocked seats; creating or activating venue seats; questionnaire publish;
     sending or editing an announcement; screening settings of a questionnaire; adding a potluck item;
     questionnaire event/series replacement. The
     announcement preview shows the recipient count and the audience (title, all members,
     staff only, tier names, event), never names. Previews fail closed: a preview read that the caller may not
     make stops the call. Event previews read event-admin routes, which need the `invite_to_event` permission, so
     the preview step fails for a staff member without it. A call with `confirm: true` skips the preview, and the
     write route applies its own permission check. This is rare, since the default is True.
   - `create_event` cannot set a status, so events start as drafts. Cancelling never refunds.
   - A questionnaire PUT tool that replaces every field (questions, options, sections) requires
     every field, so an omitted field cannot silently reset scoring or order.
   - Deletes (owner, 2026-12-08; this replaces the v1 ban): a tool that deletes rows, or that
     replaces a set and so unassigns what is left out (for example the events of a questionnaire),
     always needs `confirm: true`, and its preview shows what changes. The tools that replace
     questionnaire events and series were the first ones (#1762). The delete tools follow the same rule:
     `delete_*`, `clear_*`, `unassign_*` and the `remove_*` tools for images and series pass links (tags
     removal by name is reversible and exempt). Each is `destructive`, confirms on every call, and its
     preview is a READ of what goes away. Series and organization tags and images have no scoped READ
     route, so their preview is the notice only. A guard test enforces this by tool name and by HTTP method.
     `delete_event` and `delete_event_series` are tools too. The route refuses with a 409 when an event has
     a sold, checked-in or cancelled ticket (be#1802); the tools copy no ticket check and show that 409 as a
     tool error. Both need `confirm`. The event preview reads the event (with its attendee count) and its ticket tiers. The series preview is the notice only,
     because the preview read cannot send a query filter and no app-token read of a series by id exists.
     Deleting data about people (members, invitations, RSVPs, waitlist entries, blacklist) stays out.
8. **Scopes.** Each tool needs exactly the scopes of its route. There is no `mcp` scope. A new
   scope, **`org:settings`**, maps the `edit_organization` permission (organization profile,
   branding, tags, venues, seating layouts, resources). ADR-0018 left that key unscoped. This
   opens those REST routes to app tokens as well, with two pins. `update_contact_email` is
   session-only, because it changes where the organization's mail goes. The full organization
   edit (`PUT /organization-admin/{slug}`) is session-only, like its `GET`: it returns billing,
   tax and Stripe identity, and its body sets membership policy and payment instructions
   (`org:members` territory). App tokens edit the profile through the new
   `PATCH /organization-admin/{slug}/profile`, which has only profile fields and returns the
   public organization schema.
9. **Switches.** `MCP_ENABLED` (default `True`) and `MCP_WRITE_TOOLS` (default `True`, an
   incident switch that hides every write tool). `/mcp` and its metadata return `404` when
   `MCP_ENABLED` is off or the OAuth provider is off. `GET /api/version` reports
   `features.mcp`.
10. **Limits.** An IP throttle runs before auth, a per-user throttle on each `tools/call`, and the
    route throttles still apply. A request with an `Origin` header that is not a CORS-allowed
    origin gets `403` (logged as `mcp_origin_refused`); a request without `Origin` passes. Results are capped at about 40,000 characters, with long strings
    cut and ids kept. When that is not enough, lists are shortened, and the result says that items are missing. Logs record the tool, client, user, status and duration, never arguments or
    results.

## Consequences

- REST and MCP cannot drift: a permission fix on a route also fixes its tool. A parity test
  per read tool checks that the tool result equals the REST response minus the dropped fields.
- Middleware does not run on the sub-request. The dispatcher copies what the routes read
  (`user_location`), drops cookies, and sets `AnonymousUser` before auth.
- Tool names and input schemas are a public contract (clients cache `tools/list`). A snapshot
  test pins the names and their input fields. Changes must be additive.
- Adding a tool needs a catalog entry. The guard tests then check its route, person data,
  evaluation exclusion, delete gate, confirm set and annotations.
- `org:settings` widens what an app token can do with that scope's consent. The frontend
  consent screen needs the new label.

## Alternatives rejected

- **Tools that call services directly and re-check permissions.** The authorization rules live
  in route overrides, stacked scopes and handler redactions, and the CI guards read only the
  controller layer. Copying those rules per tool would drift.
- **Dispatch without the seam.** It works only for tokens bound to the whole origin. MCP hosts
  bind tokens to the server URL.
- **Session JWTs on `/mcp`.** They have no scopes and no consent, and a browser holds them.
- **An `mcp` scope.** The `/mcp` audience binding already limits a token to MCP. Scopes are a
  public contract.
- **Personalized public reads (OptionalAuth with app tokens).** That would widen the app-token
  surface. Public reads run as anonymous sub-requests, and organizer reads use admin routes.
