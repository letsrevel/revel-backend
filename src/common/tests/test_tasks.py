import hashlib
import io
import typing as t
from unittest import mock
from unittest.mock import MagicMock

import pytest
from django.core.files.base import ContentFile
from PIL import Image

from common.models import FileUploadAudit, QuarantinedFile, SiteSettings
from common.service.upload_service import safe_save_uploaded_file
from common.tasks import notify_malware_detected, scan_for_malware
from conftest import RevelUserFactory
from events.models import AdditionalResource, Organization
from questionnaires.models import QuestionnaireFile

pytestmark = pytest.mark.django_db


@pytest.mark.django_db(transaction=True)
@mock.patch("common.tasks.pyclamd.ClamdNetworkSocket")
def test_scan_for_malware(mock_clamd: MagicMock, revel_user_factory: RevelUserFactory) -> None:
    """Uses ``transaction=True`` because ``safe_save_uploaded_file`` schedules the
    malware scan via ``transaction.on_commit``; in default pytest-django mode the
    rolled-back transaction suppresses the callback and the scan never runs.
    """
    eicar_payload = b"X5O!P%@AP[4\\PZX54(P^)7CC)7}$EICAR-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*"
    uploader = revel_user_factory()
    org = Organization.objects.create(name="Test Organization", owner=uploader)
    additional_resource = AdditionalResource.objects.create(
        organization=org, resource_type=AdditionalResource.ResourceTypes.FILE
    )

    mock_clamd_instance = mock_clamd.return_value
    mock_clamd_instance.ping.return_value = True
    mock_clamd_instance.scan_stream.return_value = {"stream": ("FOUND", "Eicar-Test-Signature")}

    instance = safe_save_uploaded_file(
        instance=additional_resource, field="file", file=ContentFile(eicar_payload, name="eicar.txt"), uploader=uploader
    )

    # With CELERY_TASK_ALWAYS_EAGER=True, the scan task runs synchronously
    audit = FileUploadAudit.objects.first()
    assert audit is not None
    assert audit.instance_pk == instance.pk
    assert audit.status == FileUploadAudit.FileUploadAuditStatus.MALICIOUS

    instance.refresh_from_db()
    assert not instance.file

    quarantined_file = QuarantinedFile.objects.first()
    assert quarantined_file is not None
    assert quarantined_file.file.read() == eicar_payload
    assert quarantined_file.findings


@mock.patch("common.tasks.send_email.delay")
def test_notify_malware_detected(mock_send_email: MagicMock, revel_user_factory: RevelUserFactory) -> None:
    """Test that malware detection notifications are sent correctly."""

    # Create test data
    uploader = revel_user_factory()
    owner = revel_user_factory()
    org = Organization.objects.create(name="Test Organization", owner=owner)

    revel_user_factory(is_staff=True)

    file_content = b"test content"
    file_hash = hashlib.sha256(file_content).hexdigest()

    # Create file upload audit
    audit = FileUploadAudit.objects.create(
        app="events",
        model="Organization",
        instance_pk=org.pk,
        field="logo",
        file_hash=file_hash,
        uploader=uploader.email,
        status=FileUploadAudit.FileUploadAuditStatus.MALICIOUS,
    )

    # Create quarantined file
    QuarantinedFile.objects.create(
        audit=audit,
        file=ContentFile(file_content, name="test.jpg"),
        findings={"stream": ("FOUND", "Test-Virus")},
    )

    # Call the notification task
    notify_malware_detected(
        app="events",
        model="Organization",
        pk=str(org.pk),
        field="logo",
        file_hash=file_hash,
        findings={"stream": ("FOUND", "Test-Virus")},
    )

    # Verify that emails were sent
    assert mock_send_email.call_count == 3  # uploader + org owner + staff/superuser emails


@mock.patch("common.tasks.pyclamd.ClamdNetworkSocket")
def test_scan_for_malware_rescan_skips_already_quarantined_audit(
    mock_clamd: MagicMock, revel_user_factory: RevelUserFactory, settings: t.Any
) -> None:
    """Identical bytes re-uploaded to the same instance: only the audit without a QuarantinedFile
    is quarantined. The already-linked audit must not be handed to bulk_create at all — its
    ``ContentFile`` would be written to storage before the conflicting INSERT is ignored."""
    settings.FEATURE_MALWARE_SCAN = True
    findings = {"stream": ("FOUND", "Eicar-Test-Signature")}
    clamd = mock_clamd.return_value
    clamd.ping.return_value = True
    clamd.scan_stream.return_value = findings

    uploader = revel_user_factory()
    org = Organization.objects.create(name="Test Organization", owner=uploader)
    payload = b"malicious bytes"
    resource = AdditionalResource.objects.create(
        organization=org,
        resource_type=AdditionalResource.ResourceTypes.FILE,
        file=ContentFile(payload, name="evil.txt"),
    )
    file_hash = hashlib.sha256(payload).hexdigest()
    audit_kwargs: dict[str, t.Any] = {
        "app": "events",
        "model": "AdditionalResource",
        "instance_pk": resource.pk,
        "field": "file",
        "uploader": uploader.email,
    }
    first = FileUploadAudit.objects.create(
        file_hash=file_hash, status=FileUploadAudit.FileUploadAuditStatus.MALICIOUS, **audit_kwargs
    )
    QuarantinedFile.objects.create(audit=first, file=ContentFile(payload, name="evil.txt"), findings=findings)
    second = FileUploadAudit.objects.create(file_hash=file_hash, **audit_kwargs)

    with mock.patch.object(
        QuarantinedFile.objects, "bulk_create", wraps=QuarantinedFile.objects.bulk_create
    ) as bulk_create:
        scan_for_malware(app="events", model="AdditionalResource", pk=str(resource.pk), field="file")

    (created,) = bulk_create.call_args.args
    assert [q.audit_id for q in created] == [second.pk]
    second.refresh_from_db()
    assert second.status == FileUploadAudit.FileUploadAuditStatus.MALICIOUS
    assert QuarantinedFile.objects.filter(audit=second).exists()
    assert QuarantinedFile.objects.count() == 2


@mock.patch("common.tasks.notify_malware_detected.delay")
@mock.patch("common.tasks.pyclamd.ClamdNetworkSocket")
def test_quarantine_does_not_write_back_stale_fields_of_the_instance(
    mock_clamd: MagicMock, mock_notify: MagicMock, revel_user_factory: RevelUserFactory, settings: t.Any
) -> None:
    """The instance is loaded before the (slow) scan; the quarantine must only blank the file column.

    A full ``save()`` would write ``custom_domain`` back as it was when the instance was loaded, undoing a
    domain activation that committed during the scan (#1199).
    """
    settings.FEATURE_MALWARE_SCAN = True
    buffer = io.BytesIO()
    Image.new("RGB", (1, 1)).save(buffer, format="PNG")  # the logo is an ImageField: it must be a real image
    payload = buffer.getvalue()
    owner = revel_user_factory()
    org = Organization.objects.create(name="Test Organization", owner=owner, logo=ContentFile(payload, name="a.png"))
    FileUploadAudit.objects.create(
        app="events",
        model="Organization",
        instance_pk=org.pk,
        field="logo",
        file_hash=hashlib.sha256(payload).hexdigest(),
        uploader=owner.email,
    )

    def scan_while_domain_activates(_: bytes) -> dict[str, t.Any]:
        Organization.objects.filter(pk=org.pk).update(custom_domain="live.example.com")
        return {"stream": ("FOUND", "Eicar-Test-Signature")}

    clamd = mock_clamd.return_value
    clamd.ping.return_value = True
    clamd.scan_stream.side_effect = scan_while_domain_activates

    scan_for_malware(app="events", model="Organization", pk=str(org.pk), field="logo")

    org.refresh_from_db()
    assert not org.logo
    assert org.custom_domain == "live.example.com"
    mock_notify.assert_called_once()


@mock.patch("common.tasks.notify_malware_detected.delay")
@mock.patch("common.tasks.pyclamd.ClamdNetworkSocket")
def test_duplicate_scan_keeps_a_file_uploaded_meanwhile_nullable(
    mock_clamd: MagicMock, mock_notify: MagicMock, revel_user_factory: RevelUserFactory, settings: t.Any
) -> None:
    """A duplicate scan of file A must not blank the reference to file B uploaded during the scan."""
    settings.FEATURE_MALWARE_SCAN = True
    owner = revel_user_factory()
    org = Organization.objects.create(name="Test Organization", owner=owner)
    resource = AdditionalResource.objects.create(
        organization=org,
        resource_type=AdditionalResource.ResourceTypes.FILE,
        file=ContentFile(b"file a", name="a.txt"),
    )

    def scan_while_file_is_replaced(_: bytes) -> dict[str, t.Any]:
        AdditionalResource.objects.filter(pk=resource.pk).update(file="file/b.txt")
        return {"stream": ("FOUND", "Eicar-Test-Signature")}

    clamd = mock_clamd.return_value
    clamd.ping.return_value = True
    clamd.scan_stream.side_effect = scan_while_file_is_replaced

    scan_for_malware(app="events", model="AdditionalResource", pk=str(resource.pk), field="file")

    resource.refresh_from_db()
    assert resource.file.name == "file/b.txt"


@mock.patch("common.tasks.notify_malware_detected.delay")
@mock.patch("common.tasks.pyclamd.ClamdNetworkSocket")
def test_duplicate_scan_keeps_a_file_uploaded_meanwhile_non_nullable(
    mock_clamd: MagicMock, mock_notify: MagicMock, revel_user_factory: RevelUserFactory, settings: t.Any
) -> None:
    """A duplicate scan of file A must not delete the row that now holds file B (non-nullable field)."""
    settings.FEATURE_MALWARE_SCAN = True
    qf = QuestionnaireFile(
        uploader=revel_user_factory(), original_filename="a.txt", file_hash="h", mime_type="text/plain"
    )
    qf.file.save("a.txt", ContentFile(b"file a"), save=False)
    qf.file_size = 6
    qf.save()

    def scan_while_file_is_replaced(_: bytes) -> dict[str, t.Any]:
        QuestionnaireFile.objects.filter(pk=qf.pk).update(file="questionnaire_files/b.txt")
        return {"stream": ("FOUND", "Eicar-Test-Signature")}

    clamd = mock_clamd.return_value
    clamd.ping.return_value = True
    clamd.scan_stream.side_effect = scan_while_file_is_replaced

    scan_for_malware(app="questionnaires", model="QuestionnaireFile", pk=str(qf.pk), field="file")

    assert QuestionnaireFile.objects.get(pk=qf.pk).file.name == "questionnaire_files/b.txt"


@mock.patch("common.tasks.notify_malware_detected.delay")
@mock.patch("common.tasks.pyclamd.ClamdNetworkSocket")
def test_malicious_non_nullable_file_is_deleted_with_its_thumbnails(
    mock_clamd: MagicMock, mock_notify: MagicMock, revel_user_factory: RevelUserFactory, settings: t.Any
) -> None:
    """The row goes through the model's own delete(), so a QuestionnaireFile's thumbnail blob is removed too."""
    settings.FEATURE_MALWARE_SCAN = True
    qf = QuestionnaireFile(
        uploader=revel_user_factory(), original_filename="a.txt", file_hash="h", mime_type="text/plain"
    )
    qf.file.save("a.txt", ContentFile(b"file a"), save=False)
    qf.thumbnail.save("a_thumb.jpg", ContentFile(b"thumb"), save=False)
    qf.file_size = 6
    qf.save()
    thumbnail_name = qf.thumbnail.name
    assert thumbnail_name is not None
    storage = qf.thumbnail.storage
    assert storage.exists(thumbnail_name)

    clamd = mock_clamd.return_value
    clamd.ping.return_value = True
    clamd.scan_stream.return_value = {"stream": ("FOUND", "Eicar-Test-Signature")}

    scan_for_malware(app="questionnaires", model="QuestionnaireFile", pk=str(qf.pk), field="file")

    assert not QuestionnaireFile.objects.filter(pk=qf.pk).exists()
    assert not storage.exists(thumbnail_name)


@mock.patch("common.tasks.send_email.delay")
def test_notify_malware_detected_is_scoped_to_the_instance(
    mock_send_email: MagicMock, revel_user_factory: RevelUserFactory
) -> None:
    """Same bytes on two instances: notifying for one must not consume the other's audit."""
    uploader = revel_user_factory()
    owner = revel_user_factory()
    org_a = Organization.objects.create(name="Org A", owner=owner)
    org_b = Organization.objects.create(name="Org B", owner=owner)
    findings = {"stream": ("FOUND", "Test-Virus")}
    file_hash = hashlib.sha256(b"test content").hexdigest()
    audit_kwargs: dict[str, t.Any] = {
        "app": "events",
        "model": "Organization",
        "field": "logo",
        "file_hash": file_hash,
        "uploader": uploader.email,
        "status": FileUploadAudit.FileUploadAuditStatus.MALICIOUS,
    }
    FileUploadAudit.objects.create(instance_pk=org_a.pk, **audit_kwargs)
    audit_b = FileUploadAudit.objects.create(instance_pk=org_b.pk, **audit_kwargs)
    QuarantinedFile.objects.create(audit=audit_b, file=ContentFile(b"test content", name="t.jpg"), findings=findings)

    notify_malware_detected(
        app="events", model="Organization", pk=str(org_a.pk), field="logo", file_hash=file_hash, findings=findings
    )

    audit_b.refresh_from_db()
    assert audit_b.notified is False
    mock_send_email.assert_not_called()  # org_a's own audit has no quarantine row to notify from


@mock.patch("common.tasks.send_email.delay")
def test_notify_malware_detected_renders_user_notice_in_recipient_language(
    mock_send_email: MagicMock, revel_user_factory: RevelUserFactory
) -> None:
    """Workers have no active language: the uploader's notice (subject and body) is in their language.

    The call runs under an explicit English override to simulate the worker; the uploader speaks German.
    """
    from django.template.loader import render_to_string
    from django.utils import translation
    from django.utils.translation import gettext

    uploader = revel_user_factory(language="de")
    file_content = b"test content"
    file_hash = hashlib.sha256(file_content).hexdigest()
    audit = FileUploadAudit.objects.create(
        app="accounts",
        model="RevelUser",
        instance_pk=uploader.pk,
        field="profile_picture",
        file_hash=file_hash,
        uploader=uploader.username,
        status=FileUploadAudit.FileUploadAuditStatus.MALICIOUS,
    )
    QuarantinedFile.objects.create(
        audit=audit, file=ContentFile(file_content, name="test.jpg"), findings={"stream": ("FOUND", "Virus")}
    )

    with translation.override("en"):
        notify_malware_detected(
            app="accounts",
            model="RevelUser",
            pk=str(uploader.pk),
            field="profile_picture",
            file_hash=file_hash,
            findings={"stream": ("FOUND", "Virus")},
        )

    with translation.override("de"):
        expected_subject = gettext("Malware detected in your upload")
    assert expected_subject != "Malware detected in your upload"
    user_calls = [c.kwargs for c in mock_send_email.call_args_list if c.kwargs["to"] == uploader.email]
    assert len(user_calls) == 1
    assert user_calls[0]["subject"] == expected_subject
    ctx = {"user": uploader, "frontend_base_url": SiteSettings.get_solo().frontend_base_url}
    with translation.override("de"):
        assert user_calls[0]["html_body"] == render_to_string("common/emails/malware_detected_user.html", ctx)
    with translation.override("en"):
        assert user_calls[0]["html_body"] != render_to_string("common/emails/malware_detected_user.html", ctx)


def test_send_email_stores_no_task_result() -> None:
    """``CELERY_RESULT_EXTENDED`` would keep the email body and headers in the result row (#1733)."""
    from common.tasks import send_email

    assert send_email.ignore_result is True
