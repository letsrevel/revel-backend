"""The daily sweep of stored files that no row names (#1548): image files and questionnaire files."""

import os
import time
import typing as t
from unittest.mock import patch

import pytest
import structlog
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.utils import timezone

from accounts.models import RevelUser
from common.thumbnails import sweep
from events.models import Event, Organization
from oauth.models import OAuthApplication
from questionnaires.models import QuestionnaireFile

pytestmark = pytest.mark.django_db

EIGHT_DAYS = 8 * 24 * 3600


def _store(path: str, *, old: bool = True) -> str:
    name = default_storage.save(path, ContentFile(b"image"))
    if old:
        stamp = time.time() - EIGHT_DAYS
        os.utime(default_storage.path(name), (stamp, stamp))
    return name


@pytest.fixture
def media(settings: t.Any, tmp_path: t.Any, organization: Organization, user: RevelUser) -> dict[str, str]:
    """Old unreferenced files in each swept folder, and files that the sweep must keep."""
    settings.MEDIA_ROOT = str(tmp_path)
    files = {
        "logo": _store("logos/orphan.png"),
        "cover": _store("cover-art/orphan.png"),
        "oauth": _store("oauth-logos/orphan.png"),
        "profile": _store(f"protected/profile-pictures/{user.id}/orphan.jpg"),
        "referenced": _store("logos/in-use.png"),
        "referenced_derived": _store("logos/in-use_png_thumb.jpg"),
        "fresh": _store("logos/fresh.png", old=False),
        "seed": _store("logos/seed/demo.png"),
    }
    Organization.objects.filter(pk=organization.pk).update(
        logo=files["referenced"], logo_thumbnail=files["referenced_derived"]
    )
    return files


SWEPT = ("logo", "cover", "oauth", "profile")
KEPT = ("referenced", "referenced_derived", "fresh", "seed")


def test_a_dry_run_counts_and_deletes_nothing(media: dict[str, str]) -> None:
    counts = sweep.sweep_unreferenced_image_files()

    assert counts.files_unreferenced == len(SWEPT)
    assert counts.files_deleted == 0
    assert all(default_storage.exists(path) for path in media.values())


def test_a_delete_run_removes_only_old_unreferenced_files_in_the_swept_folders(media: dict[str, str]) -> None:
    counts = sweep.sweep_unreferenced_image_files(dry_run=False)

    assert counts.files_deleted == len(SWEPT)
    assert not any(default_storage.exists(media[key]) for key in SWEPT)
    assert all(default_storage.exists(media[key]) for key in KEPT)


def test_the_inverse_check_counts_named_paths_that_storage_lacks(
    media: dict[str, str], organization: Organization
) -> None:
    Organization.objects.filter(pk=organization.pk).update(cover_art="cover-art/gone.png")

    assert sweep.sweep_unreferenced_image_files().named_paths_missing == 1


def test_a_reference_written_after_the_count_keeps_the_file(media: dict[str, str], organization: Organization) -> None:
    """The delete checks the references again under the path locks."""
    Organization.objects.filter(pk=organization.pk).update(cover_art=media["cover"])
    counts = sweep.SweepCounts()

    sweep._delete_unreferenced([media["cover"], media["logo"]], counts)

    assert default_storage.exists(media["cover"])
    assert not default_storage.exists(media["logo"])
    assert counts.files_deleted == 1


def test_one_run_deletes_at_most_the_batch(media: dict[str, str]) -> None:
    with patch.object(sweep, "DELETE_BATCH", 2):
        counts = sweep.sweep_unreferenced_image_files(dry_run=False)

    assert counts.files_deleted == 2
    assert sum(not default_storage.exists(media[key]) for key in SWEPT) == 2


def test_the_task_is_a_dry_run_by_default(media: dict[str, str]) -> None:
    from common.thumbnails.tasks import sweep_unreferenced_image_files_task

    result = sweep_unreferenced_image_files_task.delay().get()

    assert result["files_unreferenced"] == len(SWEPT)
    assert result["files_deleted"] == 0


def test_files_that_users_events_and_apps_name_are_kept(
    media: dict[str, str], user: RevelUser, organization: Organization
) -> None:
    """Every model with image fields counts, the protected profile-picture paths included."""
    event = Event.objects.create(organization=organization, name="E", slug="e-1548", start=timezone.now())
    oauth_app = OAuthApplication.objects.create(
        user=user,
        name="App",
        client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
        redirect_uris="https://app.example/cb",
        registration_source=OAuthApplication.RegistrationSource.MANUAL,
    )
    picture = _store(f"protected/profile-pictures/{user.id}/mine.jpg")
    picture_thumb = _store(f"protected/profile-pictures/{user.id}/mine_jpg_thumb.jpg")
    event_cover = _store("cover-art/event.png")
    app_logo = _store("oauth-logos/app.png")
    RevelUser.objects.filter(pk=user.pk).update(profile_picture=picture, profile_picture_thumbnail=picture_thumb)
    Event.objects.filter(pk=event.pk).update(cover_art=event_cover)
    OAuthApplication.objects.filter(pk=oauth_app.pk).update(logo=app_logo)

    sweep.sweep_unreferenced_image_files(dry_run=False)

    assert all(default_storage.exists(path) for path in (picture, picture_thumb, event_cover, app_logo))
    assert not default_storage.exists(media["profile"])


def test_the_inverse_check_ignores_paths_outside_the_swept_folders(
    media: dict[str, str], organization: Organization
) -> None:
    Organization.objects.filter(pk=organization.pk).update(cover_art="cover-art/seed/gone.png")

    assert sweep.sweep_unreferenced_image_files().named_paths_missing == 0


def test_a_failed_delete_is_counted_and_the_run_goes_on(media: dict[str, str]) -> None:
    """One file that cannot be deleted must not stop the deletes of the others."""
    real_delete = default_storage.delete

    def delete_or_fail(path: str) -> None:
        if path == media["logo"]:
            raise PermissionError(path)
        real_delete(path)

    with patch.object(default_storage, "delete", side_effect=delete_or_fail):
        counts = sweep.sweep_unreferenced_image_files(dry_run=False)

    assert counts.files_failed == 1
    assert counts.files_deleted == len(SWEPT) - 1
    assert default_storage.exists(media["logo"])
    assert not any(default_storage.exists(media[key]) for key in SWEPT if key != "logo")


def test_the_beat_row_starts_as_a_dry_run_of_the_registered_task() -> None:
    """Migration 0027: a wrong task name would never run, and ``dry_run: false`` would delete on the first run."""
    import json

    from django_celery_beat.models import PeriodicTask

    from revel.celery import app

    row = PeriodicTask.objects.get(name="Sweep unreferenced image files")
    assert row.task in app.tasks
    assert row.task == "common.sweep_unreferenced_image_files"
    assert json.loads(row.kwargs) == {"dry_run": True}
    assert row.enabled


QUESTIONNAIRE_SWEPT = ("image", "document")
QUESTIONNAIRE_KEPT = ("file", "thumbnail", "preview", "fresh", "nested")


@pytest.fixture
def questionnaire_media(media: dict[str, str], user: RevelUser) -> dict[str, str]:
    """Old unreferenced questionnaire files, and files that the sweep must keep."""
    folder = f"protected/questionnaire_files/{user.id}"
    files = {
        "image": _store(f"{folder}/orphan.png"),
        "document": _store(f"{folder}/orphan.pdf"),
        "file": _store(f"{folder}/in-use.pdf"),
        "thumbnail": _store(f"{folder}/in-use_thumb.jpg"),
        "preview": _store(f"{folder}/in-use_preview.jpg"),
        "fresh": _store(f"{folder}/fresh.pdf", old=False),
        "nested": _store(f"{folder}/nested/deep.pdf"),
    }
    row = QuestionnaireFile.objects.create(
        uploader=user,
        file=files["file"],
        original_filename="in-use.pdf",
        file_hash="a" * 64,
        mime_type="application/pdf",
        file_size=5,
    )
    QuestionnaireFile.objects.filter(pk=row.pk).update(thumbnail=files["thumbnail"], preview=files["preview"])
    return files


@pytest.mark.parametrize("kwargs", [{}, {"dry_run": True}, {"dry_run": False}])
def test_the_task_only_counts_questionnaire_files_without_their_switch(
    questionnaire_media: dict[str, str], kwargs: dict[str, bool]
) -> None:
    from common.thumbnails.tasks import sweep_unreferenced_image_files_task

    result = sweep_unreferenced_image_files_task.delay(**kwargs).get()

    assert result["questionnaire_files_listed"] == len(QUESTIONNAIRE_SWEPT) + 4  # "nested" is not listed
    assert result["questionnaire_files_unreferenced"] == len(QUESTIONNAIRE_SWEPT)
    assert result["questionnaire_files_deleted"] == 0
    assert result["files_unreferenced"] == len(SWEPT)
    assert all(default_storage.exists(path) for path in questionnaire_media.values())


def test_the_questionnaire_switch_deletes_only_old_unreferenced_questionnaire_files(
    media: dict[str, str], questionnaire_media: dict[str, str]
) -> None:
    from common.thumbnails.tasks import sweep_unreferenced_image_files_task

    result = sweep_unreferenced_image_files_task.delay(dry_run=True, questionnaire_dry_run=False).get()

    assert result["questionnaire_files_deleted"] == len(QUESTIONNAIRE_SWEPT)
    assert result["files_deleted"] == 0
    assert not any(default_storage.exists(questionnaire_media[key]) for key in QUESTIONNAIRE_SWEPT)
    assert all(default_storage.exists(questionnaire_media[key]) for key in QUESTIONNAIRE_KEPT)
    assert all(default_storage.exists(path) for path in media.values())


def test_each_group_has_its_own_delete_batch(media: dict[str, str], questionnaire_media: dict[str, str]) -> None:
    from common.thumbnails.tasks import sweep_unreferenced_image_files_task

    with patch.object(sweep, "DELETE_BATCH", 1):
        result = sweep_unreferenced_image_files_task.delay(dry_run=False, questionnaire_dry_run=False).get()

    assert result["files_deleted"] == 1
    assert result["questionnaire_files_deleted"] == 1


def test_the_questionnaire_inverse_check_counts_only_its_folder(
    questionnaire_media: dict[str, str], organization: Organization
) -> None:
    Organization.objects.filter(pk=organization.pk).update(cover_art="cover-art/gone.png")
    QuestionnaireFile.objects.update(preview="protected/questionnaire_files/x/gone.jpg")

    assert sweep.sweep_unreferenced_questionnaire_files().named_paths_missing == 1
    assert sweep.sweep_unreferenced_image_files().named_paths_missing == 1


def test_a_missing_questionnaire_folder_gives_zero_counts(settings: t.Any, tmp_path: t.Any) -> None:
    settings.MEDIA_ROOT = str(tmp_path)

    assert sweep.sweep_unreferenced_questionnaire_files(dry_run=False) == sweep.SweepCounts()


def test_the_sweep_logs_counts_and_no_path(questionnaire_media: dict[str, str], user: RevelUser) -> None:
    from common.thumbnails.tasks import sweep_unreferenced_image_files_task

    with (
        patch.object(default_storage, "delete", side_effect=PermissionError(str(user.id))),
        structlog.testing.capture_logs() as logs,
    ):
        sweep_unreferenced_image_files_task.delay(questionnaire_dry_run=False).get()

    summary = next(log for log in logs if log["event"] == "unreferenced_questionnaire_files_swept")
    assert summary["files_failed"] == len(QUESTIONNAIRE_SWEPT)
    assert str(user.id) not in repr(logs)
    assert "orphan" not in repr(logs)
