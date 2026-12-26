"""Guard: every place that gives a person a Ticket or an EventRSVP is declared in ``events/service/ways_in.py``.

An AST walk (no imports of the scanned code, no DB) finds the functions that

* build or create a row: ``Ticket(...)``, ``Ticket.objects.create(...)`` and its siblings, a
  ``*_with_race_protection(Ticket, ...)`` helper, or a related manager (``event.tickets.create(...)``);
* call a shared writer (``WRITER_CALLS``): a new caller is a new way in, also when it builds no row itself.

Each one must be in ``WAYS_IN`` or be a shared writer (``SHARED_WRITERS``), whose callers are scanned instead.
Not scanned: tests, migrations and management commands (seeders).
"""
# ponytail: a model held in a variable (``model = Ticket; model(...)``) is not seen. Upgrade path: data-flow analysis.

import ast
import typing as t
from pathlib import Path

import pytest
from django.contrib import admin

from events.models import EventRSVP, Ticket
from events.service.ways_in import WAYS_IN

_SRC = Path(__file__).resolve().parents[2]

_MODELS = {"Ticket", "EventRSVP"}
_CREATE = {"create", "bulk_create", "get_or_create", "update_or_create"}
_CREATE |= {f"a{name}" for name in _CREATE}
_RACE_HELPERS = {"get_or_create_with_race_protection", "update_or_create_with_race_protection"}
_RELATED_MANAGERS = {"tickets", "rsvps"}

# The functions that write the rows for several ways in. A call to one of these names counts as a creation.
WRITER_CALLS = {"create_tickets", "create_batch", "materialize_tickets", "rsvp"}
SHARED_WRITERS = {
    "events/service/batch_ticket_service/tickets.py::create_tickets",
    "events/service/batch_ticket_service/checkout.py::_offline_checkout",
    "events/service/batch_ticket_service/checkout.py::_at_the_door_checkout",
    "events/service/batch_ticket_service/checkout.py::_free_checkout",
    "events/service/batch_ticket_service/checkout.py::_online_checkout",
    "events/service/series_pass_holder_service.py::materialize_tickets",
    "events/service/event_manager/manager.py::rsvp",
}

_HOW_TO_FIX = """
These functions give a person a Ticket or an EventRSVP, but events/service/ways_in.py does not declare them:
  {sites}
Call the shared check of the moment (see the docstring of ways_in.py), then add "path::function" to the
matching entry of WAYS_IN, or add an entry with the rules it skips and the reason for each one.
Only a helper that several ways in call belongs in SHARED_WRITERS and WRITER_CALLS of this test.
"""


def _name(node: ast.expr) -> str:
    """The last part of a name or attribute (``models.Ticket`` -> ``Ticket``), or an empty string."""
    return node.id if isinstance(node, ast.Name) else node.attr if isinstance(node, ast.Attribute) else ""


def _model_aliases(tree: ast.AST) -> set[str]:
    """The names of the two models in this file, with ``import ... as`` aliases."""
    aliases = {
        alias.asname
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
        if alias.name in _MODELS and alias.asname
    }
    return _MODELS | aliases


def _called_name(call: ast.Call) -> str:
    """The name of what the call runs. ``sync_to_async(manager.rsvp)`` and ``partial(...)`` run their argument."""
    name = _name(call.func)
    return _name(call.args[0]) if name in {"sync_to_async", "partial"} and call.args else name


def _creates(call: ast.Call, models: set[str]) -> bool:
    name = _called_name(call)
    if name in models or name in WRITER_CALLS:
        return True
    if name in _RACE_HELPERS:
        first = [*call.args[:1], *(kw.value for kw in call.keywords if kw.arg == "model")]
        return any(_name(arg) in models for arg in first)
    if name not in _CREATE or not isinstance(call.func, ast.Attribute):
        return False
    receiver = call.func.value
    if _name(receiver) in _RELATED_MANAGERS:
        return True
    return any(
        isinstance(node, ast.Attribute) and node.attr in {"objects", "_default_manager"} and _name(node.value) in models
        for node in ast.walk(receiver)
    )


def find_creators(source: str, path: str) -> dict[str, set[str]]:
    """``path::function`` of each function that creates a row -> the names of everything that function calls."""
    tree = ast.parse(source)
    models = _model_aliases(tree)
    calls: dict[str, set[str]] = {}
    creators: set[str] = set()

    def visit(node: ast.AST, function: str) -> None:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            function = node.name
        if isinstance(node, ast.Call):
            site = f"{path}::{function}"
            calls.setdefault(site, set()).add(_called_name(node))
            if _creates(node, models):
                creators.add(site)
        for child in ast.iter_child_nodes(node):
            visit(child, function)

    visit(tree, "<module>")
    return {site: calls[site] for site in creators}


@pytest.fixture(scope="module")
def creators() -> dict[str, set[str]]:
    """Every creator in the production code."""
    found: dict[str, set[str]] = {}
    scanned = 0
    for file in sorted(_SRC.rglob("*.py")):
        relative = file.relative_to(_SRC)
        if {"tests", "migrations", "management"} & set(relative.parts):
            continue
        scanned += 1
        found.update(find_creators(file.read_text(), relative.as_posix()))
    assert scanned > 100, f"guard scanned only {scanned} files; the walk is probably broken"
    return found


def _code_sites() -> set[str]:
    return {site for way_in in WAYS_IN.values() if way_in.check for site in way_in.sites}


@pytest.mark.parametrize(
    "snippet",
    [
        "Ticket(event=e)",
        "models.EventRSVP(event=e)",
        "Ticket.objects.create(event=e)",
        "models.Ticket._default_manager.bulk_create(rows)",
        "EventRSVP.objects.filter(x=1).update_or_create(user=u)",
        "update_or_create_with_race_protection(EventRSVP, q, d)",
        "get_or_create_with_race_protection(model=models.EventRSVP, q=q)",
        "event.tickets.create(user=u)",
        "user.rsvps.get_or_create(event=e)",
        "from events.models import Ticket as T\nT(event=e)",
        "service.create_batch(items)",
        "EventManager(u, e).rsvp(answer)",
        "await sync_to_async(manager.rsvp)(answer)",
        "partial(service.create_batch, items)",
    ],
)
def test_guard_sees_each_way_to_create(snippet: str) -> None:
    """Each shape of a creation counts."""
    assert list(find_creators(snippet, "x.py")) == ["x.py::<module>"]


@pytest.mark.parametrize(
    "snippet",
    [
        "TicketTier(event=e)",
        "TicketTier.objects.create(event=e)",
        "Ticket.objects.filter(user=u).update(status=s)",
        "event.ticket_tiers.create(name=n)",
        "get_or_create_with_race_protection(Bookmark, q, d)",
    ],
)
def test_guard_ignores_other_writes(snippet: str) -> None:
    """Other models, and writes that create nothing, do not count."""
    assert find_creators(snippet, "x.py") == {}


def test_every_creator_is_declared(creators: dict[str, set[str]]) -> None:
    """A place that creates a row is a declared way in, or a shared writer."""
    undeclared = sorted(set(creators) - _code_sites() - SHARED_WRITERS)
    assert not undeclared, _HOW_TO_FIX.format(sites="\n  ".join(undeclared))


def test_no_declaration_is_stale(creators: dict[str, set[str]]) -> None:
    """A declared function still exists and still creates rows."""
    stale = sorted((_code_sites() | SHARED_WRITERS) - set(creators))
    assert not stale, f"These functions create no Ticket or EventRSVP any more; drop or update them: {stale}"


def test_every_way_in_calls_its_check(creators: dict[str, set[str]]) -> None:
    """The declared function calls the shared check of its moment, itself or through the shared writer it calls."""
    writers = {site.rpartition("::")[2]: creators[site] for site in SHARED_WRITERS}
    missing = []
    for name, way_in in WAYS_IN.items():
        for site in way_in.sites if way_in.check else ():
            calls = creators[site]
            reachable = calls.union(*(writers[call] for call in calls & set(writers)))
            if way_in.check not in reachable:
                missing.append(f"{name}: {site} does not call {way_in.check}")
    assert not missing, "\n".join(missing)


def test_every_skipped_rule_has_a_reason() -> None:
    """A skipped rule without a reason says nothing to the next reader."""
    assert [(name, rule) for name, way_in in WAYS_IN.items() for rule, why in way_in.skips.items() if not why] == []


def test_admin_pages_that_add_rows_are_declared() -> None:
    """An admin page or inline that can add a Ticket or an EventRSVP is a declared way in."""
    declared = {site.rpartition("::")[2] for way_in in WAYS_IN.values() if not way_in.check for site in way_in.sites}
    pages: list[type[t.Any]] = []
    for model, page in admin.site._registry.items():
        pages += [type(page)] if model in (Ticket, EventRSVP) else []
        pages += [inline for inline in page.inlines if inline.model in (Ticket, EventRSVP)]
    # A page that adds no rows switches the permission off in its own ``has_add_permission``.
    adding = {page.__name__ for page in pages if "has_add_permission" not in vars(page)}
    assert adding == declared, "Switch the add permission off, or declare the page in events/service/ways_in.py."
