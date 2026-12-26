"""Row locks on several rows of one model, in pk order (the global lock order)."""

import typing as t

from django.db import connection, models, transaction


def lock_row(model: type[models.Model], pk: t.Any) -> None:
    """Lock one row ``FOR NO KEY UPDATE`` until the transaction ends.

    A coverage check reads the links, and ``series_pass_admin_service.add_tier_links`` reads the rule. Both take
    this lock on the same row first, so the second one waits and then reads the committed state of the first.
    ``NO KEY`` does not conflict with the ``KEY SHARE`` that a deferred foreign key insert takes at commit.

    Outside an atomic block there is no transaction to hold the lock (and ``select_for_update`` raises), so the
    call does nothing.
    """
    lock_rows(model, [pk])


def lock_rows(model: type[models.Model], pks: t.Collection[t.Any]) -> None:
    """Lock several rows of one model as ``lock_row`` does, in pk order (the global lock order)."""
    if pks and transaction.get_connection().in_atomic_block:
        rows = model._base_manager.select_for_update(no_key=True).filter(pk__in=pks).order_by("pk")
        list(rows.values_list("pk", flat=True))


def lock_rows_key_share(model: type[models.Model], pks: t.Collection[t.Any]) -> set[t.Any]:
    """Lock the rows that a write is about to link, ``FOR KEY SHARE``, in pk order; return the pks that exist.

    Django's foreign keys are deferred, so a link to a deleted row fails only at commit, as a 500. The commit-time
    check takes this same lock. Taking it before the write moves the answer forward: the call waits for a delete in
    flight, and the pk is then missing from the result. Or a later delete waits for the caller's transaction.
    ``KEY SHARE`` conflicts with a delete and with ``FOR UPDATE``, not with a plain UPDATE or ``FOR NO KEY UPDATE``.
    So it adds no conflict with the writers that update these rows in another order. The ORM has no such mode.

    Args:
        model: The model of the rows.
        pks: Their primary keys (not ``None``).

    Returns:
        The primary keys that still exist. Compare them with the wanted ones.
    """
    if not pks:
        return set()
    quote = connection.ops.quote_name
    table, column = quote(model._meta.db_table), quote(model._meta.pk.attname)
    sql = f"SELECT {column} FROM {table} WHERE {column} = ANY(%s) ORDER BY {column} FOR KEY SHARE"  # noqa: S608  # nosec B608 - identifiers from model meta
    with connection.cursor() as cursor:
        cursor.execute(sql, [list(pks)])
        return {row[0] for row in cursor.fetchall()}
