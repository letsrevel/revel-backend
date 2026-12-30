"""English writes the day before the month with a 24-hour clock; other languages are unchanged (#2108)."""

from datetime import UTC, datetime
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import pytest
from django import forms
from django.contrib.admin.widgets import AdminDateWidget, AdminSplitDateTime
from django.utils import formats, translation

from accounts.models import RevelUser
from events.utils import format_event_datetime, get_invitation_message
from notifications.enums import NotificationType
from notifications.models import Notification
from notifications.service.digest import NotificationDigest
from notifications.utils import format_datetime
from wallet.apple.formatting import format_date_compact, format_date_full, format_date_year

VIENNA = ZoneInfo("Europe/Vienna")
# 19:00 in Vienna.
MOMENT = datetime(2026, 2, 6, 18, 0, tzinfo=UTC)

# The non-English values are what the release before #2108 rendered.
EXPECTED: dict[str, dict[str, str]] = {
    "en": {
        "full": "Friday, 6 February 2026 at 19:00 CET",
        "short": "6 Feb 2026 at 19:00",
        "wallet_compact": "6 Feb, 19:00",
        "wallet_date": "6 Feb 2026",
        "wallet_full": "6 Feb 2026, 19:00",
        "invitation": "6 February 2026",
        "django_datetime": "6 February 2026, 19:00",
        "django_date": "6 February 2026",
    },
    "de": {
        "full": "Freitag, 6. Februar 2026, 19:00 CET",
        "short": "6. Feb 2026, 19:00",
        "wallet_compact": "6. Feb, 19:00",
        "wallet_date": "6. Feb 2026",
        "wallet_full": "6. Feb 2026, 19:00",
        "invitation": "Februar 6, 2026",
        "django_datetime": "6. Februar 2026 19:00",
        "django_date": "6. Februar 2026",
    },
    "it": {
        "full": "Venerdì 6 Febbraio 2026, 19:00 CET",
        "short": "6 Feb 2026, 19:00",
        "wallet_compact": "6 Feb, 19:00",
        "wallet_date": "6 Feb 2026",
        "wallet_full": "6 Feb 2026, 19:00",
        "invitation": "Febbraio 6, 2026",
        "django_datetime": "Venerdì 06 Febbraio 2026 19:00",
        "django_date": "06 Febbraio 2026",
    },
    "fr": {
        "full": "vendredi 6 février 2026, 19:00 CET",
        "short": "6 Fév 2026, 19:00",
        "wallet_compact": "6 Fév, 19:00",
        "wallet_date": "6 Fév 2026",
        "wallet_full": "6 Fév 2026, 19:00",
        "invitation": "février 6, 2026",
        "django_datetime": "6 février 2026 19:00",
        "django_date": "6 février 2026",
    },
    "es": {
        "full": "viernes, 6 de febrero de 2026, 19:00 CET",
        "short": "6 Feb 2026, 19:00",
        "wallet_compact": "6 Feb, 19:00",
        "wallet_date": "6 Feb 2026",
        "wallet_full": "6 Feb 2026, 19:00",
        "invitation": "febrero 6, 2026",
        "django_datetime": "6 de febrero de 2026 a las 19:00",
        "django_date": "6 de febrero de 2026",
    },
    "pt": {
        "full": "Sexta-feira, 6 de Fevereiro de 2026, 19:00 CET",
        "short": "6 Fev 2026, 19:00",
        "wallet_compact": "6 Fev, 19:00",
        "wallet_date": "6 Fev 2026",
        "wallet_full": "6 Fev 2026, 19:00",
        "invitation": "Fevereiro 6, 2026",
        "django_datetime": "6 de Fevereiro de 2026 às 19:00",
        "django_date": "6 de Fevereiro de 2026",
    },
}


@pytest.mark.parametrize("language", list(EXPECTED))
def test_every_date_format_per_language(language: str) -> None:
    event = MagicMock()
    event.city.timezone = "Europe/Vienna"
    event.start = MOMENT
    event.invitation_message = "{event_date}"
    local = MOMENT.astimezone(VIENNA)

    with translation.override(language):
        actual = {
            "full": format_event_datetime(MOMENT, event),
            "short": format_datetime(local, "short"),
            "wallet_compact": format_date_compact(MOMENT, tz=VIENNA),
            "wallet_date": format_date_year(MOMENT, tz=VIENNA),
            "wallet_full": format_date_full(MOMENT, tz=VIENNA),
            "invitation": get_invitation_message("Ann", event),
            "django_datetime": formats.date_format(local, "DATETIME_FORMAT"),
            "django_date": formats.date_format(local, "DATE_FORMAT"),
        }
        assert format_datetime(local, "full") == format_event_datetime(MOMENT, event)

    assert actual == EXPECTED[language]


@pytest.mark.django_db
@pytest.mark.parametrize("language", list(EXPECTED))
def test_digest_uses_the_shared_short_format(language: str, user: RevelUser) -> None:
    """The one place where the other five languages change too: it used a fixed US format for all of them."""
    user.language = language
    user.save(update_fields=["language"])
    notification = Notification.objects.create(
        user=user, notification_type=NotificationType.EVENT_REMINDER, context={"event_name": "Party"}, title="Hello"
    )
    Notification.objects.filter(pk=notification.pk).update(created_at=MOMENT)

    _, text_body, html_body = NotificationDigest(user, Notification.objects.filter(user=user)).build_digest_content()

    assert EXPECTED[language]["short"] in text_body
    assert EXPECTED[language]["short"] in html_body


def test_english_other_django_display_formats() -> None:
    local = MOMENT.astimezone(VIENNA)

    with translation.override("en"):
        assert formats.time_format(local) == "19:00"
        assert formats.date_format(local, "MONTH_DAY_FORMAT") == "6 February"
        assert formats.date_format(local, "SHORT_DATE_FORMAT") == "06/02/2026"
        assert formats.date_format(local, "SHORT_DATETIME_FORMAT") == "06/02/2026 19:00"


def test_english_admin_input_parsing_is_unchanged() -> None:
    """The English format module sets display formats only; typed input still parses the Django way."""
    split = forms.SplitDateTimeField(widget=AdminSplitDateTime)
    date = forms.DateField(widget=AdminDateWidget)
    expected = datetime(2026, 2, 6, 19, 0, tzinfo=VIENNA)

    with translation.override("en"):
        for typed in ("2026-02-06", "02/06/2026"):  # month before day, as before
            assert date.clean(typed) == expected.date()
            assert split.clean([typed, "19:00"]) == expected
        assert formats.get_format("FIRST_DAY_OF_WEEK") == 0
