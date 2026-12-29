"""GDPR export includes the per-organization announcement mutes (#1031)."""

import json
import zipfile
from io import BytesIO

import pytest

from accounts.models import RevelUser
from accounts.service import gdpr

pytestmark = pytest.mark.django_db


def _export(user: RevelUser) -> dict[str, object]:
    export = gdpr.generate_user_data_export(user)
    with zipfile.ZipFile(BytesIO(export.file.read()), "r") as zip_file:
        with zip_file.open("revel_user_data.json") as json_file:
            data: dict[str, object] = json.load(json_file)
    return data


def test_export_without_preferences_row(user: RevelUser) -> None:
    user.notification_preferences.delete()
    user = RevelUser.objects.get(pk=user.pk)

    assert _export(user)["notification_preferences"] is None
