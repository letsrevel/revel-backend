"""The ``/metrics`` view.

``django_prometheus`` serves a fresh multiprocess registry when ``PROMETHEUS_MULTIPROC_DIR`` is set. That
registry ignores collectors on the default registry, so a scrape-time collector would never be exported.
This view adds those collectors to the multiprocess registry. Without the env var it serves the default
registry, as before.
"""

import os

import prometheus_client
from django.http import HttpRequest, HttpResponse
from prometheus_client import multiprocess

from common.observability.metrics import POST_DEPLOY_TASKS_FAILED


def metrics_view(request: HttpRequest) -> HttpResponse:
    """Export the metrics in the Prometheus text format."""
    if "PROMETHEUS_MULTIPROC_DIR" in os.environ or "prometheus_multiproc_dir" in os.environ:
        registry = prometheus_client.CollectorRegistry()
        multiprocess.MultiProcessCollector(registry)  # type: ignore[no-untyped-call]
        registry.register(POST_DEPLOY_TASKS_FAILED)
    else:
        registry = prometheus_client.REGISTRY
    return HttpResponse(prometheus_client.generate_latest(registry), content_type=prometheus_client.CONTENT_TYPE_LATEST)
