"""Add ``me:potluck`` to dynamically registered clients that still hold the untouched seed (#1911).

``OAuthApplication.save()`` seeds a DCR client with the whole scope vocabulary on INSERT only. Discovery advertises
every scope and DOT checks a request strictly against ``allowed_scopes``, so without this an existing connector that
requests ``scopes_supported`` gets ``invalid_scope`` and cannot reconnect at all.

Only a client whose ``allowed_scopes`` is exactly the pre-change vocabulary gets the new scope: a list an admin
narrowed stays as it is. The list is a frozen literal, never ``oauth.scopes.SCOPES``, so the migration means the same
thing whatever the registry holds later. ``QuerySet.update()`` skips ``save()`` and the app service, so ``verified`` is
not reset and no token is revoked. The previous release reads the new list safely: it drops unknown scopes.
"""

import typing as t

from django.apps.registry import Apps
from django.db import migrations
from django.db.backends.base.schema import BaseDatabaseSchemaEditor

PRE_CHANGE_SCOPES: frozenset[str] = frozenset(
    {
        "openid",
        "profile",
        "email",
        "offline_access",
        "me:read",
        "org:read",
        "org:settings",
        "org:events",
        "org:tickets",
        "org:checkin",
        "org:members",
        "org:announcements",
        "org:questionnaires",
        "org:polls",
        "org:potluck",
    }
)
NEW_SCOPE = "me:potluck"
POST_CHANGE_SCOPES: frozenset[str] = PRE_CHANGE_SCOPES | {NEW_SCOPE}


def _retarget(apps: Apps, source: frozenset[str], target: frozenset[str]) -> None:
    """Set ``allowed_scopes`` to ``target`` on DCR apps whose list is exactly ``source``.

    The read locks the rows until the transaction ends, so an admin edit cannot slip in between the check and the
    write. ``backfill_dcr_me_potluck`` re-runs the forward step after the rollout.
    """
    application = apps.get_model("oauth", "OAuthApplication")
    rows: t.Iterable[tuple[t.Any, list[str] | None]] = application.objects.select_for_update().filter(
        registration_source="dcr"
    ).values_list("pk", "allowed_scopes")
    ids = [pk for pk, scopes in rows if set(scopes or ()) == source]
    if ids:
        application.objects.filter(pk__in=ids).update(allowed_scopes=sorted(target))


def add_me_potluck(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    """Forward: untouched DCR seeds gain ``me:potluck``."""
    _retarget(apps, PRE_CHANGE_SCOPES, POST_CHANGE_SCOPES)


def remove_me_potluck(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    """Backward: DCR apps holding exactly the post-change list lose ``me:potluck`` again."""
    _retarget(apps, POST_CHANGE_SCOPES, PRE_CHANGE_SCOPES)


class Migration(migrations.Migration):
    dependencies = [
        ("oauth", "0003_random_logo_upload_names"),
    ]

    operations = [
        migrations.RunPython(add_me_potluck, remove_me_potluck),
    ]
