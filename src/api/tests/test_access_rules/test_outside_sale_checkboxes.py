"""An event with a required checkbox is not sold on an outside platform (#2071)."""

import pytest

from api.tests.helpers.access import run_job
from api.tests.helpers.organizer import Organizer
from api.tests.test_access_rules.test_outside_sale import (
    _assert_stopped,
    _change_unnoticed,
    _edit,
    _link,
    _listing,
    _live_listing,
    _on_sale,
    _reconcile,
    _step,
)
from integrations import registry
from integrations.enums import IntegrationErrorCode as Code
from integrations.tests.fake_provider import FakeProvider

pytestmark = pytest.mark.django_db


@pytest.fixture
def platform(monkeypatch: pytest.MonkeyPatch) -> FakeProvider:
    """The fake outside platform, registered as ``fake``."""
    provider = FakeProvider()
    monkeypatch.setattr(registry, "PROVIDERS", {"fake": provider})
    return provider


_BOX = {"text": "I accept the house rules.", "required": True}


@pytest.mark.parametrize("auto_sync", [True, False], ids=["auto", "manual"])
def test_the_outside_sale_stops_when_the_event_gets_a_required_checkbox(
    organizer: Organizer, platform: FakeProvider, auto_sync: bool
) -> None:
    """Nobody can answer the checkbox on the other platform. An optional one does not matter."""
    event = _live_listing(organizer, platform, auto_sync=auto_sync)
    _edit(organizer, event, checkboxes=[{**_BOX, "required": False}])
    assert _on_sale(_listing(platform))

    _edit(organizer, event, checkboxes=[_BOX])

    _assert_stopped(platform, event, Code.EVENT_REQUIRED_CHECKBOX)
    for step, payload in (("push", None), ("publish", None), ("resume", {})):
        refused = _step(organizer, event, step, payload)
        assert (refused.status_code, refused.json()["code"]) == (400, Code.EVENT_REQUIRED_CHECKBOX), step


def test_the_sweep_stops_the_sale_of_an_event_with_a_required_checkbox(
    organizer: Organizer, platform: FakeProvider
) -> None:
    event = _live_listing(organizer, platform, auto_sync=False)
    _change_unnoticed(event, checkboxes=[_BOX])

    _reconcile()

    _assert_stopped(platform, event, Code.EVENT_REQUIRED_CHECKBOX)


def test_a_draft_with_a_required_checkbox_keeps_its_outside_sale(organizer: Organizer, platform: FakeProvider) -> None:
    """As for a questionnaire: no sweep, push or resume of a draft stops a sale that runs outside."""
    event = _live_listing(organizer, platform)
    _change_unnoticed(event, status="draft", checkboxes=[_BOX])

    _reconcile()
    assert _on_sale(_listing(platform))
    run_job("integrations.push_event_link", str(_link(event).pk))
    assert _on_sale(_listing(platform))
    assert _step(organizer, event, "resume", {}).status_code == 200
    assert _on_sale(_listing(platform))

    organizer.set_status(event, "open")
    _assert_stopped(platform, event, Code.EVENT_REQUIRED_CHECKBOX)
