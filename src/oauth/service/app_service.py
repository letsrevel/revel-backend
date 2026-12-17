"""Developer-app lifecycle for the self-service portal (spec §8.3)."""

import typing as t

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from oauth2_provider.generators import generate_client_secret

from accounts.models import RevelUser
from oauth import schema
from oauth.exceptions import AppLimitReachedError
from oauth.models import OAuthApplication
from oauth.service import token_service


def create_app(user: RevelUser, payload: schema.OAuthAppCreatePayload) -> tuple[OAuthApplication, str | None]:
    """Register a manual app owned by ``user``.

    Every field is copied across by name rather than by unpacking the payload, so a field added
    to the schema later cannot silently become a field set on the model — which is the whole
    reason ``skip_authorization`` is absent from the schema in the first place (R-78).

    Args:
        user: The owner-to-be.
        payload: The validated registration request.

    Returns:
        The saved app and, for a confidential client, its plaintext secret — the only time it
        exists in readable form, since the column stores a hash.

    Raises:
        AppLimitReachedError: The user already owns ``OAUTH_MAX_APPS_PER_USER`` apps.
        ValidationError: ``OAuthApplication.clean()`` refused the redirect URIs or the scopes.
    """
    # ponytail: the cap is checked outside a lock, so two concurrent creates can both pass it
    # and leave the user one app over the limit. Upgrading means locking the user's rows (or a
    # DB-level count constraint); it is not done because the ceiling is anti-abuse rather than
    # a security boundary, and the next create is refused either way.
    if OAuthApplication.objects.filter(user=user).count() >= settings.OAUTH_MAX_APPS_PER_USER:
        raise AppLimitReachedError()
    confidential = payload.client_type == OAuthApplication.CLIENT_CONFIDENTIAL
    raw_secret: str = generate_client_secret() if confidential else ""
    app = OAuthApplication(
        user=user,
        registration_source=OAuthApplication.RegistrationSource.MANUAL,
        client_secret=raw_secret,
        name=payload.name,
        description=payload.description,
        client_type=payload.client_type,
        redirect_uris=" ".join(payload.redirect_uris),
        allowed_scopes=payload.allowed_scopes,
        homepage_url=payload.homepage_url,
        privacy_policy_url=payload.privacy_policy_url,
    )
    app.full_clean()
    app.save()
    return app, (raw_secret or None)


# Edits that change what the consent screen shows or where a code is sent; they void ``verified``.
VERIFIED_RESET_FIELDS = ("name", "description", "redirect_uris", "allowed_scopes", "homepage_url", "privacy_policy_url")


def match_trusted_client(redirect_uris: list[str]) -> dict[str, t.Any] | None:
    """Return the ``OAUTH_DCR_TRUSTED_CLIENTS`` entry that owns EVERY one of ``redirect_uris``, else ``None``.

    Exact string match only. A mix of a trusted and an untrusted URI, or URIs of two vendors, matches nothing.
    """
    if not redirect_uris:
        return None
    for entry in settings.OAUTH_DCR_TRUSTED_CLIENTS.values():
        if all(uri in entry["redirect_uris"] for uri in redirect_uris):
            return entry
    return None


def apply_trusted_client(app: OAuthApplication, *, verify: bool = True) -> bool:
    """Force the vendor identity on a DCR app whose redirect URIs all belong to one trusted vendor.

    With ``verify=False`` the name and homepage are forced but ``verified`` is left as it is, so a staff
    decision to unverify one registration survives a later client update. Returns ``True`` when the app
    matched. The caller decides what an unmatched app means.
    """
    entry = match_trusted_client(app.redirect_uris.split())
    if entry is None:
        return False
    app.name = entry["name"]
    app.homepage_url = entry.get("homepage_url", "")
    fields = ["name", "homepage_url", "updated"]
    if verify:
        app.verified = True
        fields.append("verified")
    app.save(update_fields=fields)
    return True


def unverify(app: OAuthApplication) -> None:
    """Clear ``verified`` after an edit an operator has not reviewed (for example a new logo)."""
    if app.verified:
        app.verified = False
        app.save(update_fields=["verified", "updated"])


@transaction.atomic
def update_app(app: OAuthApplication, data: dict[str, t.Any]) -> OAuthApplication:
    """Apply a partial update; narrowing ``allowed_scopes`` revokes what held a removed scope.

    The revocation is the point of the transaction: an app whose scopes were narrowed must not
    keep handing out tokens that carry the scope its owner just withdrew.
    ``OAuthApplication.save()`` deliberately re-seeds ``allowed_scopes`` on insert only, so
    shrinking to nothing stays nothing instead of inverting into the widest possible grant.

    Args:
        app: The app being edited, already proven to belong to the caller.
        data: ``OAuthAppUpdatePayload.model_dump(exclude_unset=True)`` — the payload is the
            allow-list of what a developer may change.

    Returns:
        The saved app.

    Raises:
        ValidationError: A field was sent as an explicit ``null``, or
            ``OAuthApplication.clean()`` refused the new values.
    """
    # Lock the row and judge the edit against the stored version it overwrites, not the copy loaded
    # earlier: an operator may have verified (or another edit may have changed) the app since then.
    app = OAuthApplication.objects.select_for_update().get(pk=app.pk)
    fields = dict(data)
    # An explicit JSON ``null`` validates against every ``X | None`` field on the payload and
    # survives ``exclude_unset``, so it has to be refused here: ``None`` is only pydantic's
    # "unset" marker in this schema, and no field is nullable by request — clearing scopes is
    # ``[]`` and a client must always keep at least one redirect URI. Left unchecked it is a 500
    # in two different ways. The two list fields raise ``TypeError`` immediately below
    # (``" ".join(None)``, ``set(None)``). The four text fields are ``blank=True``, so
    # ``Model.clean_fields()`` *skips* them (Django treats None as an empty value for a blank
    # field) and ``full_clean()`` passes — then Postgres refuses the NULL at ``save()`` with an
    # ``IntegrityError``. Neither is mapped to a status code, so both fell through to a 500.
    nulled = sorted(field for field, value in fields.items() if value is None)
    if nulled:
        raise ValidationError({field: [str(_("This field may not be null."))] for field in nulled})
    if "redirect_uris" in fields:
        fields["redirect_uris"] = " ".join(fields["redirect_uris"])
    removed = set(app.allowed_scopes) - set(fields.get("allowed_scopes", app.allowed_scopes))
    # An operator verified the app as it looked then: a changed name, redirect target or scope
    # set is a different app, so the badge and the trust it carries are cleared (``unverify``).
    reverify = any(f in fields and fields[f] != getattr(app, f) for f in VERIFIED_RESET_FIELDS)
    for field, value in fields.items():
        setattr(app, field, value)
    # Written even when the loaded row says ``False``: an operator may have verified the app since the
    # read, and a partial save does not rewrite columns it does not name.
    if reverify:
        app.verified = False
        fields["verified"] = False
    app.full_clean()
    app.save(update_fields=[*fields, "updated"])
    if removed:
        token_service.revoke_scoped_tokens(app, removed)
    return app


def rotate_secret(app: OAuthApplication) -> str:
    """Issue a new client secret and return its plaintext.

    Existing tokens survive: the secret authenticates the *client* at the token endpoint and is
    not what a user granted, so re-keying is a credential rotation, not a revocation.

    Args:
        app: The confidential app being re-keyed.

    Returns:
        The new plaintext secret; the column keeps only its hash.

    Raises:
        ValidationError: The app is a public client, which has no secret to rotate.
    """
    if app.client_type != OAuthApplication.CLIENT_CONFIDENTIAL:
        raise ValidationError({"client_type": [str(_("A public client has no client secret to rotate."))]})
    # Annotated because DOT's generator is untyped, and mypy --strict refuses to return Any.
    raw: str = generate_client_secret()
    app.client_secret = raw
    # ``updated`` is ``auto_now``, which only fires for fields named in ``update_fields``.
    app.save(update_fields=["client_secret", "updated"])
    return raw


def set_active(app: OAuthApplication, active: bool) -> OAuthApplication:
    """Switch an app on or off, revoking everything it holds when switching it off.

    ``OAuthApplication.is_usable()`` already refuses a deactivated app at every DOT entry point,
    so revoking is belt and braces for the in-flight tokens rather than the gate itself.

    Args:
        app: The app being toggled.
        active: The new state.

    Returns:
        The saved app.
    """
    app.is_active = active
    app.save(update_fields=["is_active", "updated"])
    if not active:
        token_service.revoke_app_tokens(app)
    return app


def deactivate_apps_owned_by(user: RevelUser) -> tuple[int, int]:
    """Switch off every app ``user`` owns and revoke what those apps hold, for every user.

    The disarm half of a global ban (R-116). ``token_service.revoke_user_tokens`` filters on the
    *resource owner*, so it clears what the banned user granted to other people's apps but
    nothing that other people granted to theirs — leaving a banned developer operating their own
    client against those users' data. The blast radius is intended and is the point: every user
    of the app loses access, and ``is_active`` is reversible if the ban is lifted.

    Dynamically registered apps have no owner (``user`` is NULL by ``clean()``), so they are
    never caught here; a DCR client is nobody's to disarm.

    Args:
        user: The banned owner.

    Returns:
        ``(apps deactivated, credentials revoked)``.
    """
    apps = list(OAuthApplication.objects.filter(user=user, is_active=True))
    if not apps:
        return 0, 0
    OAuthApplication.objects.filter(pk__in=[app.pk for app in apps]).update(is_active=False, updated=timezone.now())
    # Per-app rather than one set-based sweep: ``OAUTH_MAX_APPS_PER_USER`` (10 by default) bounds
    # the loop, and this runs once per ban.
    revoked = sum(token_service.revoke_app_tokens(app) for app in apps)
    return len(apps), revoked


def delete_app(app: OAuthApplication) -> None:
    """Delete an app, which is the strongest revocation available.

    Every credential table FKs the application with ``on_delete=CASCADE`` (access tokens,
    refresh tokens, ID tokens and pending grants), so there is nothing left to revoke
    afterwards — ``test_delete_revokes_and_removes`` pins that assumption rather than paying for
    a redundant sweep on every delete.

    Args:
        app: The app to delete.
    """
    app.delete()
