"""What a failed domain ban run writes to the logs (#1650)."""

import io
import logging
import typing as t
import uuid
from unittest.mock import MagicMock, patch

import pytest
from celery.app.trace import build_tracer
from django.conf import settings
from structlog.stdlib import ProcessorFormatter
from structlog.testing import capture_logs

from accounts.models import GlobalBan, RevelUser
from accounts.service.global_ban_service import process_domain_ban

pytestmark = pytest.mark.django_db


class TestProcessDomainBanTaskFailure:
    """A failed run logs the type of the error, and never the text, which can quote the domain (#1650)."""

    DOMAIN = "quoted-domain.example"

    def _run(self, admin_user: RevelUser, retries: int) -> tuple[list[t.Any], str, MagicMock]:
        """Run the task as a worker does, after ``retries`` retries. Return our logs, Celery's, and the resend."""
        from accounts.tasks import process_domain_ban_task as task

        ban = GlobalBan(ban_type=GlobalBan.BanType.DOMAIN, value=self.DOMAIN, created_by=admin_user)
        GlobalBan.objects.bulk_create([ban])  # no signal: the task must not start on its own
        spec = t.cast(dict[str, t.Any], settings.LOGGING)["formatters"]["json"]
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        handler.setFormatter(
            ProcessorFormatter(processor=spec["processor"], foreign_pre_chain=spec["foreign_pre_chain"])
        )
        trace_logger = logging.getLogger("celery.app.trace")
        level = trace_logger.level
        trace_logger.addHandler(handler)
        trace_logger.setLevel(logging.INFO)
        task_id = str(uuid.uuid4())
        request = {"id": task_id, "retries": retries, "is_eager": False, "ignore_result": True, "delivery_info": {}}
        try:
            with (
                patch(
                    "accounts.service.global_ban_service.process_domain_ban",
                    side_effect=ValueError(f"bad value {self.DOMAIN}"),
                ),
                patch.object(task, "signature_from_request") as resend,
                capture_logs() as logs,
            ):
                build_tracer(task.name, task, app=task.app)(task_id, [str(ban.id)], {}, request)
        finally:
            trace_logger.removeHandler(handler)
            trace_logger.setLevel(level)
        return logs, stream.getvalue(), resend

    def test_retry(self, admin_user: RevelUser) -> None:
        logs, celery_output, resend = self._run(admin_user, retries=1)
        (entry,) = [log for log in logs if log["event"] == "domain_ban_task_failed"]
        assert (entry["error"], entry["retry"]) == ("ValueError", 1)
        assert "process_domain_ban_task" in entry["exception"]
        assert self.DOMAIN not in str(entry)
        assert "DomainBanTaskError('ValueError')" in celery_output
        assert self.DOMAIN not in celery_output
        assert (resend.call_args.kwargs["retries"], resend.call_args.kwargs["countdown"]) == (2, 120)
        resend.return_value.apply_async.assert_called_once_with()

    def test_failure_after_the_last_retry(self, admin_user: RevelUser) -> None:
        _, celery_output, resend = self._run(admin_user, retries=3)
        assert "DomainBanTaskError('ValueError')" in celery_output
        assert "Traceback" in celery_output
        assert self.DOMAIN not in celery_output
        resend.return_value.apply_async.assert_not_called()


def test_a_successful_run_does_not_log_the_domain(admin_user: RevelUser) -> None:
    ban = GlobalBan.objects.create(
        ban_type=GlobalBan.BanType.DOMAIN, value="quoted-domain.example", created_by=admin_user
    )
    with capture_logs() as logs:
        process_domain_ban(ban)
    assert [log["ban_id"] for log in logs if log["event"] == "domain_ban_processed"] == [str(ban.id)]
    assert "quoted-domain" not in str(logs)
