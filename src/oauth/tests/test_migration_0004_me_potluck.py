"""Data migration ``0004``: untouched DCR scope seeds gain ``me:potluck``; every other client keeps its list (#1911)."""

import importlib
import typing as t

import pytest
from django.apps import apps

from accounts.models import RevelUser
from oauth.models import OAuthApplication

pytestmark = pytest.mark.django_db

migration = importlib.import_module("oauth.migrations.0004_dcr_allowed_scopes_me_potluck")
add_me_potluck: t.Callable[..., None] = migration.add_me_potluck
remove_me_potluck: t.Callable[..., None] = migration.remove_me_potluck
PRE = sorted(migration.PRE_CHANGE_SCOPES)
POST = sorted(migration.PRE_CHANGE_SCOPES | {"me:potluck"})


def _app(
    name: str, scopes: list[str], *, source: str, owner: RevelUser | None = None, **extra: t.Any
) -> OAuthApplication:
    """Insert a row through the ORM with an explicit scope list (``save`` seeds only an empty DCR list)."""
    app = OAuthApplication(
        name=name,
        client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
        redirect_uris="https://app.example/cb",
        allowed_scopes=scopes,
        registration_source=source,
        user=owner,
        **extra,
    )
    app.save()
    return app


def _scopes(app: OAuthApplication) -> list[str]:
    app.refresh_from_db()
    return list(app.allowed_scopes)


def test_the_frozen_list_is_the_pre_change_vocabulary() -> None:
    """Pinned literally, so the migration cannot silently follow the live registry."""
    assert "me:potluck" not in PRE
    assert {"openid", "me:read", "org:potluck", "org:read"} <= set(PRE)
    assert len(PRE) == 15


def test_forward_adds_the_scope_to_an_untouched_dcr_seed() -> None:
    app = _app("seed", PRE, source=OAuthApplication.RegistrationSource.DCR, verified=False)

    add_me_potluck(apps, None)

    assert _scopes(app) == POST


def test_forward_keeps_a_narrowed_dcr_list() -> None:
    narrowed = ["openid", "me:read"]
    app = _app("narrow", narrowed, source=OAuthApplication.RegistrationSource.DCR)
    revoked = _app("revoked", ["openid"], source=OAuthApplication.RegistrationSource.DCR)
    # ``save`` seeds an empty DCR list on INSERT, so revoke everything afterwards, as the scope-shrink path does.
    OAuthApplication.objects.filter(pk=revoked.pk).update(allowed_scopes=[])
    # A superset that is not the exact seed (an admin added something unknown) is not an "untouched seed" either.
    extra = _app("extra", [*PRE, "custom:thing"], source=OAuthApplication.RegistrationSource.DCR)

    add_me_potluck(apps, None)

    assert _scopes(app) == narrowed
    assert _scopes(revoked) == []
    assert _scopes(extra) == [*PRE, "custom:thing"]


def test_forward_keeps_a_manual_app_with_the_full_old_list(user: RevelUser) -> None:
    app = _app("manual", PRE, source=OAuthApplication.RegistrationSource.MANUAL, owner=user)

    add_me_potluck(apps, None)

    assert _scopes(app) == PRE


def test_forward_does_not_touch_verified_or_other_fields(user: RevelUser) -> None:
    verified = _app("verified", PRE, source=OAuthApplication.RegistrationSource.DCR, verified=True)
    unverified = _app("unverified", PRE, source=OAuthApplication.RegistrationSource.DCR, verified=False)
    before = {a.pk: (a.verified, a.is_active, a.name, a.redirect_uris) for a in (verified, unverified)}

    add_me_potluck(apps, None)

    for app in (verified, unverified):
        assert _scopes(app) == POST
        assert (app.verified, app.is_active, app.name, app.redirect_uris) == before[app.pk]
    assert verified.verified is True and unverified.verified is False


def test_forward_is_idempotent() -> None:
    app = _app("seed", PRE, source=OAuthApplication.RegistrationSource.DCR)
    add_me_potluck(apps, None)
    add_me_potluck(apps, None)
    assert _scopes(app) == POST


def test_backward_removes_the_scope_from_an_exact_post_change_dcr_list(user: RevelUser) -> None:
    seed = _app("seed", POST, source=OAuthApplication.RegistrationSource.DCR)
    narrowed = _app("narrow", ["openid", "me:potluck"], source=OAuthApplication.RegistrationSource.DCR)
    manual = _app("manual", POST, source=OAuthApplication.RegistrationSource.MANUAL, owner=user)

    remove_me_potluck(apps, None)

    assert _scopes(seed) == PRE
    assert _scopes(narrowed) == ["openid", "me:potluck"]
    assert _scopes(manual) == POST


def test_forward_then_backward_round_trips() -> None:
    app = _app("seed", PRE, source=OAuthApplication.RegistrationSource.DCR)
    add_me_potluck(apps, None)
    remove_me_potluck(apps, None)
    assert _scopes(app) == PRE


def test_the_backfill_command_catches_rows_registered_by_old_containers(revel_user_factory: t.Any) -> None:
    """An old container seeds the old list after 0004 ran: the command fixes only that row, and re-runs are no-ops."""
    from django.core.management import call_command

    late = _app("Late DCR", PRE, source="dcr")
    narrowed = _app("Narrowed DCR", ["openid", "org:read"], source="dcr")
    manual = _app("Manual", PRE, source="manual", owner=revel_user_factory())

    call_command("backfill_dcr_me_potluck")

    assert _scopes(late) == POST
    assert _scopes(narrowed) == ["openid", "org:read"]
    assert _scopes(manual) == PRE

    call_command("backfill_dcr_me_potluck")
    assert _scopes(late) == POST
