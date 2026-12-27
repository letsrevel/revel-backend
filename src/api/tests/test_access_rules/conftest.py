"""Fixtures of the access rule tests: the outside world is faked, and mail goes to its real address."""

import typing as t
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest

from api.tests.helpers.http import send_mail_to_real_addresses
from api.tests.helpers.organizer import Organizer
from api.tests.helpers.outside import Outside, outside_world


@pytest.fixture(autouse=True)
def outside(settings: t.Any, tmp_path: Path) -> Iterator[Outside]:
    """Fake every outside service; any other connection fails the test.

    A ticket mail carries a PDF and wallet passes. No access rule is about them and they are slow to make, so the PDF
    is a stub and the wallets are off, as in an installation without their keys.
    """
    settings.APPLE_WALLET_PASS_TYPE_ID = settings.GOOGLE_WALLET_ISSUER_ID = ""
    with outside_world(settings, tmp_path) as world, patch("weasyprint.HTML") as html:
        html.return_value.write_pdf.return_value = b"%PDF-1.4"
        yield world


@pytest.fixture
def organizer(db: None, outside: Outside) -> Organizer:
    """The owner of a public organization, who sets things up through the API."""
    send_mail_to_real_addresses()
    return Organizer()
