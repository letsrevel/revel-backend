"""Every way to remove a payment with its account is known, so no platform fee is lost without a record."""

import ast
import typing as t
from pathlib import Path

from django.conf import settings as django_settings
from django.db.models import CASCADE, Model

from accounts.models import RevelUser
from events.models import MembershipPayment, Organization, Payment


def test_every_cascade_path_to_a_payment_is_decided() -> None:
    """A delete along one of these foreign keys removes payments, and their fees with them."""
    seen: set[type[Model]] = set()
    todo: list[type[Model]] = [Payment, MembershipPayment]
    paths: set[str] = set()
    while todo:
        model = todo.pop()
        if model in seen:
            continue
        seen.add(model)
        for field in model._meta.concrete_fields:
            if field.is_relation and getattr(field.remote_field, "on_delete", None) is CASCADE:
                target = t.cast(type[Model], field.related_model)
                paths.add(f"{model._meta.label}.{field.name}")
                if target not in (RevelUser, Organization):
                    todo.append(target)

    assert paths == {
        "events.Event.event_series",
        "events.Event.organization",
        "events.EventSeries.organization",
        "events.MembershipPayment.subscription",
        "events.MembershipSubscription.organization",
        "events.MembershipSubscription.user",
        "events.Payment.ticket",
        "events.Payment.user",
        "events.Ticket.event",
        "events.Ticket.tier",
        "events.Ticket.user",
        "events.TicketTier.event",
    }, (
        "The CASCADE paths to Payment and MembershipPayment changed. Decide if "
        "record_fees_of_removed_payments must run before a delete along the new path, then update this set."
    )


def _deletes_a_user(call: ast.Call) -> bool:
    """``user.delete()``, ``some_user.delete()``, ``self.user().delete()`` or a ``RevelUser`` queryset delete."""
    if not isinstance(call.func, ast.Attribute) or call.func.attr != "delete":
        return False
    receiver: ast.expr = call.func.value
    last = receiver.func if isinstance(receiver, ast.Call) else receiver
    name = last.attr if isinstance(last, ast.Attribute) else last.id if isinstance(last, ast.Name) else ""
    if name in ("user", "users") or name.endswith(("_user", "_users")):
        return True
    return any(isinstance(node, ast.Name) and node.id == "RevelUser" for node in ast.walk(receiver))


def test_only_the_deletion_task_deletes_a_user() -> None:
    """Another user delete would skip the fee records. A delete through a neutral name is not seen here."""
    root = Path(django_settings.BASE_DIR)
    found: set[str] = set()
    for path in root.rglob("*.py"):
        parts = path.relative_to(root).parts
        if {"tests", "commands", "migrations", ".venv"} & set(parts) or path.name.startswith(("test_", "conftest")):
            continue
        tree = ast.parse(path.read_text())
        if any(isinstance(node, ast.Call) and _deletes_a_user(node) for node in ast.walk(tree)):
            found.add("/".join(parts))

    assert found == {"accounts/tasks/gdpr.py"}
