# Authentication & Sessions

Revel's API authenticates first-party clients with short-lived **JWT access tokens** and rotating **refresh tokens** (ninja-jwt), kept in a server-side ledger so that every session can be found and revoked. This page covers the token model, how sessions end, and the controls that guard sign-up and key material. Third-party apps use a separate credential system; see the [OAuth developer guide](../developer-guide/oauth.md).

## Token model

| Token | Lifetime | Setting |
|---|---|---|
| Access | 1 hour | `ACCESS_TOKEN_LIFETIME_HOURS` |
| Refresh | 30 days | `REFRESH_TOKEN_LIFETIME_DAYS` |

Tokens are HS256 JWTs signed with `SECRET_KEY` (see [Key rotation](#key-rotation)), with the audience from `JWT_AUDIENCE`. The API returns both tokens in the response body; the web frontend keeps the access token in memory only and stores the refresh token in an httpOnly cookie set by its own server. The backend never puts a JWT in a cookie (its only auth-flow cookies are the short-lived OIDC `state`, and, for sign-in on a custom domain, `oidc_return_host` and `oidc_confirm`).

`POST /api/auth/refresh` **rotates** the refresh token on every use: the presented token is blacklisted and a new pair is issued. Rotation is implemented in `accounts/service/token_refresh.py`, not by ninja-jwt's stock view.

## Lineages

Every refresh token belongs to a **lineage**, one login. The lineage id is the `sid` claim; the token a login mints has no `sid`, so its own `jti` stands in for it. Rotation stamps `sid` on every token it issues and records each one as an `OutstandingToken` owned by the user. Without that record, a revocation could not find tokens that were minted after the login.

```mermaid
flowchart LR
    Login["Login<br/>(jti = A)"] -->|"refresh"| T1["Token B<br/>sid = A"]
    T1 -->|"refresh"| T2["Token C<br/>sid = A"]
    Login2["Login on another device<br/>(jti = X)"] -->|"refresh"| U1["Token Y<br/>sid = X"]
```

Rotation, the reuse grace, logout and `blacklist_user_tokens` all take the **user-row lock** (`SELECT ... FOR NO KEY UPDATE`), so they serialize per user. A logout or a ban can therefore never miss a token that is being minted at the same moment.

## Logout

`POST /api/auth/logout` with `{"refresh": "<token>"}` returns `204` and revokes the presented token **and every live token of its lineage**. The user's other logins (another browser, a phone) stay signed in. A stale, already-rotated token still logs its own lineage out. An invalid, expired or forged token answers `401`.

The access token already issued stays valid until it expires (at most one hour); logout revokes the ability to refresh.

## Revoking every session

Some events end all of a user's sessions, not one lineage. They call `accounts.jwt.blacklist_user_tokens(user)` (the recovery paths call `accounts.service.account.revoke_all_credentials(user)`, which also detaches linked Telegram accounts), which blacklists every outstanding refresh token (including those issued by rotation) and also revokes the OAuth app tokens the user authorized:

| Event | Where |
|---|---|
| Password reset (also detaches linked Telegram accounts) | `accounts/service/account.py` |
| Email change confirmed | `accounts/service/account.py` |
| Admin password change (also detaches linked Telegram accounts) | `accounts/admin/user.py` |
| Global ban | `accounts/service/global_ban_service.py` |
| OIDC adoption of an unverified account | `accounts/service/oidc.py` |
| Adoption of an unverified account (verifying a contested one, password reset on an unverified one) | `accounts/service/account.py` |

A **tenant-domain** session is handled differently: it carries `tenant_host` claims and is refused whenever its host stops serving, on every request and at refresh time. See [White-Label](white-label.md).

### `credentials_changed_at`

Blacklisting refresh tokens leaves already-issued access tokens alive for up to an hour. `RevelUser.credentials_changed_at` closes that gap: when a password reset or the adoption of an unverified account (OIDC login, a password reset, or verifying a contested account) stamps it, any access token whose `iat` is earlier is refused with `401` (`common/auth_base.py`). `iat` has whole-second precision, so a token minted in the same second as the change still passes. The same timestamp voids pending email-change links and email-verification links issued before it. Verification links carry an `iat`; one minted in an earlier second than the stamp is refused (same whole-second rule as access tokens). Links minted before they carried an `iat` are refused once the account has been stamped, and still work on an account that never was.

### Security recency fields

`RevelUser` records when each security-relevant property last changed: `credentials_changed_at`, `email_changed_at` (a confirmed email change), `totp_changed_at` (2FA turned on or off) and `identities_changed_at` (an OIDC identity linked or unlinked). The undo of an email change turns 2FA off only when `totp_changed_at` is after the change, and removes identities created at or after it.

## Impersonated sessions

An impersonation access token carries the `is_impersonated` claim. `BaseJWTAuth.jwt_authenticate` keeps the validated claims on `request.jwt_claims`. The permission class `NotImpersonated` (`common/permissions.py`) answers `403` with `{"detail": ..., "code": "impersonated_session"}` when the claim is set. It also refuses a request with no claims.

These routes use it: 2FA setup, enable and disable; email-change request; deletion request; personal data export; identity unlink; OAuth consent screen and decision; OAuth app create, update, secret rotation, delete, activate and logo upload; Telegram connect and disconnect; referral Stripe onboarding; organization Stripe connect; organization API token create, update and delete; staff add and staff permission update; webhook writes; ownership transfer actions.

## Undoing an email change

When an email change is confirmed, the old address gets a single-use undo link (`EmailChange` row). The link is valid for `EMAIL_CHANGE_REVERT_LIFETIME_HOURS` (default `72`). `POST /account/email-change-revert` with `{"token": ...}` does the undo (`accounts/service/email_change_revert.py`):

- It restores the old address.
- It ends all sessions (`blacklist_user_tokens`) and stamps `credentials_changed_at`.
- It removes the password and sends a password-reset email to the old address.
- It turns 2FA off, with a new secret, if `totp_changed_at` is later than the email change.
- It removes OIDC identities linked after the email change.
- It removes the Telegram links of the account.
- It voids the undo links of later email changes.

A refused undo burns the link, except a refusal with `email_taken` (a verified account holds the old address). That link stays usable until it expires, so the owner can retry after the address is free.

While an undo is possible, a deletion request and a deletion confirmation are refused (`400`). A password-reset link or a deletion link made for another address than the current address of the account is refused, also when the change commits during the request (the address is checked again on the locked row).

## Refresh reuse grace

A browser can lose the response to a refresh, or two tabs can refresh at once. Strict single-use rotation would log the user out in both cases, so a just-rotated token may be exchanged **once more** within `REFRESH_TOKEN_REUSE_GRACE_SECONDS` (default `30`; `0` is strict).

- The grace is **cache-backed**: rotation writes a `refresh_rotated:<jti>` marker and the second exchange claims a single-use `refresh_grace_used:<jti>` key. If the cache is unavailable the reuse is refused (fail strict), never a 500.
- Only rotation writes the marker, so a token blacklisted any other way (logout, password reset, ban) never qualifies.
- A lineage with no live token left cannot be revived by the grace, and inactive users never qualify.
- Replaying a rotated token outside the grace, or a second time inside it, is a `401`.

## Emailed link tokens

Single-use links sent by email (verify email, password reset, email-change confirmation, unsubscribe) fail with `400` and a stable machine-readable `code` instead of a message clients would have to match on:

```json
{"detail": "Token has expired.", "code": "token_expired"}
```

`code` is `invalid_token` or `token_expired` (`LinkTokenErrorSchema`, `accounts/exceptions.py`). `detail` is translated and must never be matched on. Renaming a code is a breaking change.

## OIDC sign-in and account adoption

Revel is an OIDC relying party ([ADR-0016](../adr/0016-oidc-relying-party.md)). When the IdP asserts a verified email that matches an existing account, the account is linked. If that existing account was **never verified**, nobody proved the address belonged to whoever set its password, so linking would let a pre-registered attacker keep access (fixed in v2.36.2). `_adopt_unverified_account` therefore resets it as if it had been created by OIDC:

- marked email-verified, with an **unusable password**;
- 2FA turned off and its secret regenerated;
- every session and app token revoked (`blacklist_user_tokens`);
- linked Telegram accounts detached;
- `credentials_changed_at` stamped.

A verified existing account is linked without any of this.

**On a custom domain.** OIDC sign-in can also start on an organization's custom domain (`return_host`). The callback then goes to a platform confirm page, not to the tenant. The user confirms the destination there. The tenant gets a single-use hand-off token (about 60 seconds), and the session is bound to that host. The `oidc_confirm` HttpOnly cookie (path `/api/auth/oidc`) binds the confirm step to the browser. Staff and superuser accounts cannot use this flow. See [SSO on custom domains](white-label.md#sso-on-custom-domains).

**Browser binding of the hand-off (#1897).** The one-time token that the frontend redeems at `POST /auth/oidc/exchange` can be bound to the browser that started the sign-in. The API cannot set that cookie itself: the frontend server calls the exchange, on the host where the sign-in started (the platform host or the custom domain), and the API is on a different host. So the frontend owns the secret:

1. Before it opens `/auth/oidc/{provider}/start`, the frontend makes a random secret and keeps it in its own HttpOnly cookie. Use 32 random bytes encoded as base64url (43 ASCII characters). The exchange accepts only ASCII and at most 256 characters: a non-ASCII secret is a refusal that consumes the token, and a longer one fails request validation (422) without consuming it (`__Host-` prefix, `Secure`, `SameSite=Lax` so that it survives the redirect back from the provider). Its max-age must cover the whole bound flow: the state (10 minutes), the tenant confirm (5 minutes) and the hand-off token (`OIDC_LOGIN_TOKEN_LIFETIME`), plus a margin, so about 20 minutes. A cookie that expires first makes the exchange refuse, and so consume, a valid hand-off.
2. It sends only the SHA-256 hex digest as `binding_hash` (exactly 64 lowercase hex characters, else the browser goes to the login page with `error=oidc_state`). The secret never goes in a URL.
3. The API keeps the digest in the state entry and copies it into the `oidc-login` token, or into the `oidc-confirm-tenant` token and then the `oidc-login-tenant` token (claim `exchange_binding`).
4. The frontend server posts `{"token": ..., "binding": <secret>}` to the exchange. It does not delete the cookie: the cookie expires by itself, and the next start overwrites it.

One sign-in at a time per browser: the frontend keeps one secret cookie, and a new start replaces it. An older attempt that is still running then fails at its exchange (its token is consumed), and the user starts again. The exchange response must not delete the cookie: the server sees only the value that came with the request, so a delete could remove the secret of a newer attempt that started in the meantime. A leftover secret is harmless: it only matches a token bound to its hash, and that token is single use.

**Rollback.** Once the frontend sends the binding, roll the API back only together with the frontend, or keep `OIDC_EXCHANGE_REQUIRE_BINDING` off. An API from before this change ignores `binding_hash` and `binding`: sign-in still works, but the hand-off is not bound to the browser while that version runs.

A bound token is refused with the same `401` as an invalid token when `binding` is missing or does not hash to the digest (constant-time compare). A token without a binding is accepted while `OIDC_EXCHANGE_REQUIRE_BINDING` is `False` (the default, for the rollout: the backend ships first, then the frontend sends the binding, then the setting is turned on, at least 20 minutes after the frontend release, because a sign-in already started can still produce an unbound token through its state entry (10 minutes), its pending tenant confirm (5 minutes) and the hand-off token itself (`OIDC_LOGIN_TOKEN_LIFETIME`, 60 seconds by default; wait longer if it was raised)); with it `True` such a token gets the same `401`. Every one of these refusals **burns** the token. The digest comes from whoever built the `/start` link, so a token that its own frontend could not redeem must not stay redeemable for anyone else. The `oidc_confirm` cookie is the opposite case: the API picks that secret, so a mismatch there does not burn the pending token. Do not align the two. The 2FA branch checks the binding before it returns the temporary token.

The frontend must therefore **always** call the exchange when it lands on `/auth/callback?token=...`, with `binding: null` when it has no secret, so that a failed hand-off is consumed at once. Its cookie uses the `__Host-` name prefix (`Path=/`, no `Domain`), so a sibling subdomain cannot plant a secret.

**Failure redirect.** Every start or callback failure sends the browser to a login page with `?error=oidc_<code>`. When the sign-in started on a custom domain, `/start` also sets the HttpOnly cookie `oidc_return_host` (path `/api/auth/oidc`, `SameSite=Lax`, same lifetime as the state). The cookie is only a hint, and only for the callback of the attempt that set it (its `state` must be the one in the state cookie): the failure handler checks the host again with `tenant_service.active_tenant_host` and sends the browser to that custom domain's `/login` only when the host is still active and the code is about the flow (`denied`, `provider`, `state`). Codes about the account (`banned`, `inactive`, `staff_tenant`, `unverified_email`, `no_email`) always go to the platform `/login`: the organization controls the DNS of its custom domain. Otherwise the browser goes to the platform `/login`.

## Unverified accounts

Until its email is verified, nothing proves an account belongs to the person who set its password, 2FA or profile, and an unauthenticated request must never change what such an account stores.

**No session without a verified email.** `POST /auth/token/pair` (once the password is correct) and `POST /auth/token/pair/otp` answer `403` with `{"detail": "Please verify your email address before signing in.", "code": "email_not_verified"}` (clients branch on `code`; `detail` is translated) for a non-guest account whose email is unverified; a wrong password gets the usual refusal, so the response never says whether an account exists. The check is `auth_service.require_verified_email`. Refresh rotation refuses such an account like any other dead session (`401`, the presented token is blacklisted). Per-request session access-token validation is unchanged, but the other long-lived channels hold to the same rule: an OAuth app token of an unverified non-guest is refused on API routes, userinfo and the OAuth refresh grant (`common/authentication.py` and `oauth/validator.py`, `401` or `invalid_grant`), and the Telegram bot treats a linked unverified non-guest like a deactivated account (`telegram/middleware.py`, via `is_session_allowed`). The frontend handles the code with a message and a "resend verification email" action. Guests never log in with a password and are not subject to the check; verification, email-change confirmation and OIDC all produce verified accounts before issuing a session.

**Repeat signup is a contest, not an overwrite.** `POST /account/register` with the address of an unverified account changes nothing the account stores. It stamps `RevelUser.signup_contested_at`, sends a fresh verification link, validates the referral code (`422` if invalid) without applying it, and answers `201` with a body built from the submitted payload only. A **verified** address still gets `400`, and so does a guest address (which also receives the activation email).

**Adoption.** The first proof of ownership restarts the account through `adopt_unverified_account` in `accounts/service/account.py`: `reset_unverified_credentials` (new password or an unusable one, 2FA off with a new secret, every session and app token revoked, Telegram accounts detached, `credentials_changed_at` stamped), then, only if the account was contested, a profile reset (preferred name, pronouns, bio, phone, picture; names and `language` are kept) and deletion of its `Referral`, then the account is marked verified and `signup_contested_at` cleared. Adoption (OIDC login, a password reset, or verifying a contested account) restarts the account as described; an uncontested verification link only marks it verified.

| Trigger | What happens |
|---|---|
| OIDC login asserting the address | Adopted with an unusable password. |
| Verification link on a **contested** account (old or new link) | Adopted with an unusable password; the response still carries a session, and a password-reset email is sent so the person can set a password. |
| Verification link on an uncontested account | Marked verified; password, profile and 2FA are kept. |
| Password reset on an unverified, non-guest account | Adopted with the new password (profile and referral reset only if contested). A verified account keeps its 2FA. |

`verify_email` loads the user with `select_for_update`, so concurrent links cannot interleave. Data the account created before a restart (tickets, memberships, questionnaire answers) stays attached to it. Creating an organization requires a verified email.

Every verification email also carries a "didn't sign up? delete your account" link to `/account/confirm-deletion`, the same link the verification reminders carry.

Referral invitations are enrolled by a single `post_save` receiver (`accounts/signals.py`) when a non-guest account becomes verified, whichever path does it. An account that is already verified is enrolled by `confirm_email_change` when its new address holds an approved invitation. An email change never enrols a person who already has a referral code, active or disabled.

## 2FA on every sign-in

Every sign-in that issues tokens asks for the TOTP code when 2FA is on:

- `POST /auth/token/pair` answers `{"type": "otp", "token": ...}`. The client finishes at `POST /auth/token/pair/otp`.
- `POST /auth/oidc/exchange` answers `{"type": "otp", "token": ..., "return_url": ...}`. The client finishes at `POST /auth/token/pair/otp`. A wrong code burns the temporary token, so the user starts the OIDC sign-in again.
  On a custom domain the temporary token has type `totp-access-tenant`, and `POST /auth/token/pair/otp` binds the session to its host. See [SSO on custom domains](white-label.md#sso-on-custom-domains).
- `POST /account/verify` and `POST /account/email-change-confirm` answer `token: {"type": "otp", "token": ...}` instead of a token pair.

Enabling or disabling 2FA (`POST /otp/verify`, `POST /otp/disable`) needs the account `password` in the payload. An account with no usable password gets `400` and must set a password first. A wrong password gets `400`. After 5 wrong passwords the account is locked for 15 minutes: the answer is `429` with `{"detail", "code": "password_locked"}` and a `Retry-After` header (`accounts/service/totp_settings.py`). The state is two cache keys, like the TOTP lock, and `DISABLE_THROTTLING` does not turn it off. Disable checks the TOTP code first, then the password.

## 2FA failure lock

`accounts/service/totp.py` (`verify_totp`) is the only place a TOTP code is checked: login step 2 (`verify_otp_jwt`), enabling 2FA and disabling it all call it, so they share one counter per account. Request throttles are per IP or per user and do not stop a distributed guesser; this one is per account.

- Five consecutive wrong codes lock verification for 15 minutes (`FAILURE_THRESHOLD`, `LOCK_SECONDS`). A correct code resets the counter. While locked even the correct code is refused and the counter is untouched, so the lock is never extended.
- The response is `429` with `{"detail", "code": "totp_locked"}` and a `Retry-After` header in seconds (`TOTPLockedError`, rendered in `accounts/exception_handlers.py`). Below the threshold a wrong code keeps its old answer (`401` at login, `403` on enable and disable). `POST /auth/token/pair` is unchanged: a locked account still gets its temporary token, so the lock reveals nothing before the password is proven.
- When the lock starts, the owner gets one `totp_locked` email (`send_account_email`, dispatched `on_commit`) and a `totp_verification_locked` warning is logged with the user id and where it happened.
- State is two cache keys (`totp:fail:<id>`, `totp:lock:<id>`), no migration. It is a security control, so `DISABLE_THROTTLING` does not turn it off; if the cache is unreachable the request fails with a 500 rather than letting guesses through. A cache flush also clears locks.
- `verify_otp_jwt` blacklists the temporary token in its own short `transaction.atomic` and calls `verify_totp` *after* it. Raising `TOTPLockedError` out of a savepoint would otherwise roll back the blacklist row and the `on_commit` email.
- Any future second factor (recovery codes, for instance) must go through `verify_totp` so it shares the counter.

## Bot protection (Cloudflare Turnstile)

`accounts/service/turnstile.py`, configured in `revel/settings/turnstile.py`.

- It is **on only when both** `TURNSTILE_SITE_KEY` and `TURNSTILE_SECRET_KEY` are set. A half-configured pair is treated as off (with a warning), so a typo cannot block every sign-up.
- It gates **registration**, **guest RSVP** (`/events/{id}/rsvp/{answer}/public`), **guest checkout** (`/events/{id}/checkout/public`) and **questionnaire answers of guests** (`/events/{id}/questionnaires/public`). Each takes a `turnstile_token` in its payload; a missing or rejected token is a `400`.
- It fails **closed** on a missing or rejected token (and on any 4xx from Cloudflare), and fails **open** when Cloudflare is unreachable or reports a 5xx or `internal-error`: an outage is not attacker-controlled, and blocking every real sign-up during one is the worse failure.
- On a [custom domain](white-label.md), the widget only renders on hostnames in its allowlist. The hostname must be listed for sign-up, guest RSVP and guest checkout alike; Revel keeps the list in step automatically. See [Turnstile](../guides/white-label/operators.md#turnstile).

## Key rotation

`SECRET_KEY` and `SALT_KEY` can be rotated without invalidating live tokens or encrypted data:

- Sign with `common.keys.signing_key()`; verify against `verification_keys()`, which is the current key followed by `SECRET_KEY_FALLBACKS`. Never read `settings.SECRET_KEY` directly.
- `SALT_KEY_FALLBACKS` does the same for encrypted fields, and `manage.py rotate_encrypted_fields` re-encrypts existing rows (`--dry-run` first, `--verify` after).
- Unsubscribe links outlive any fallback window, so they take their own list, `UNSUBSCRIBE_SIGNING_KEYS`. `manage.py check` warns with `common.W006` until it is set, and `common.W007` flags a primary salt containing a comma.
- Rotation is a two-phase rollout (introduce the new key as a fallback, then promote it), because old and new containers run side by side during a deploy.

The full procedure and its pitfalls are in [Engineering notes](../engineering-notes.md#key-rotation-secret_key-salt_key).

## Admin hardening

- State-changing admin actions (global ban, send verification / password-reset email, convert guest, retry delivery, domain activate/fail/remove, referral approve/reject) are declared with `permissions=["change"]`, so a view-only admin group can't run them.
- Reverting an object from its history page in the Django admin requires **change** permission, not just view (`HistoryRevertRequiresChangeMixin`).
- Log events pass through a scrubber that redacts password, token, secret and `Authorization` fields (`scrub_pii`), and Silk's sensitive-key list includes the refresh and access token fields.
- Silk (the profiler, off unless `SILK_PROFILER` is set) is browsable by superusers only, because it records request bodies and headers.

## Related

- [File Security](security.md): upload scanning and EXIF stripping
- [White-Label](white-label.md): tenant-bound sessions and Turnstile on custom domains
- [Third-party apps (OAuth)](../developer-guide/oauth.md): app tokens and what they can reach
- [ADR-0016: Generic OIDC login](../adr/0016-oidc-relying-party.md)
- [ADR-0018: OAuth 2.1 / OIDC provider](../adr/0018-oauth-oidc-provider.md)
- [Engineering notes](../engineering-notes.md): refresh rotation invariants and key rotation
