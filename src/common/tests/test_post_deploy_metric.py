"""Tests for the ``revel_post_deploy_tasks_failed`` gauge (#1715).

The post-deploy runner is a one-shot container, so a gauge set there is never scraped. The gauge is
computed at scrape time from ``PostDeployTaskRun`` and must appear on the real ``/metrics`` view,
both on the default registry and on the multiprocess registry (which ignores the default one).
"""

import re
import typing as t
from pathlib import Path

import pytest

from common.models import PostDeployTaskRun

Status = PostDeployTaskRun.Status
NAME = "revel_post_deploy_tasks_failed"


def _sample(body: str, task_id: str) -> float | None:
    match = re.search(rf'^{NAME}{{task_id="{re.escape(task_id)}"}} (\S+)$', body, re.M)
    return float(match.group(1)) if match else None


@pytest.fixture(params=["default", "multiprocess"])
def metrics_body(
    request: pytest.FixtureRequest, client: t.Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> t.Callable[[], str]:
    if request.param == "multiprocess":
        monkeypatch.setenv("PROMETHEUS_MULTIPROC_DIR", str(tmp_path))
    else:
        monkeypatch.delenv("PROMETHEUS_MULTIPROC_DIR", raising=False)

    def get() -> str:
        response = client.get("/metrics")
        assert response.status_code == 200
        return str(response.content.decode())

    return get


@pytest.mark.django_db
def test_failed_row_is_one_and_succeeded_row_is_zero(metrics_body: t.Callable[[], str]) -> None:
    PostDeployTaskRun.objects.create(task_id="broken", release="1.0.0", status=Status.FAILED)
    PostDeployTaskRun.objects.create(task_id="fine", release="1.0.0", status=Status.SUCCEEDED)
    PostDeployTaskRun.objects.create(task_id="later", release="1.0.0", status=Status.SKIPPED)
    body = metrics_body()
    assert _sample(body, "broken") == 1.0
    assert _sample(body, "fine") == 0.0
    assert _sample(body, "later") == 0.0


@pytest.mark.django_db
def test_recovered_task_clears_the_gauge(metrics_body: t.Callable[[], str]) -> None:
    run = PostDeployTaskRun.objects.create(task_id="flaky", release="1.0.0", status=Status.FAILED)
    assert _sample(metrics_body(), "flaky") == 1.0
    run.status = Status.SUCCEEDED
    run.save()
    assert _sample(metrics_body(), "flaky") == 0.0


@pytest.mark.django_db
def test_gauge_is_declared_without_rows(metrics_body: t.Callable[[], str]) -> None:
    assert f"# TYPE {NAME} gauge" in metrics_body()


@pytest.mark.django_db
def test_scrape_survives_a_database_error(metrics_body: t.Callable[[], str], monkeypatch: pytest.MonkeyPatch) -> None:
    from django.db import DatabaseError

    def boom(*args: t.Any, **kwargs: t.Any) -> t.NoReturn:
        raise DatabaseError("down")

    monkeypatch.setattr(PostDeployTaskRun.objects, "values_list", boom)
    body = metrics_body()  # the view still answers 200
    assert _sample(body, "any") is None
    assert f"# TYPE {NAME} gauge" in body
