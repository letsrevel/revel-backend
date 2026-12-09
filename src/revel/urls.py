"""URL configuration for revel project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/5.2/topics/http/urls/

Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""

from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.http import HttpRequest, HttpResponseRedirect
from django.shortcuts import redirect
from django.urls import include, path, reverse
from django.views.generic import RedirectView

from api.api import api
from common.observability.views import metrics_view
from mcp_server.views import mcp_view

admin.site.name = f"{settings.SITE_NAME} v{settings.VERSION}"
admin.site.index_title = f"Welcome to {settings.SITE_NAME} v{settings.VERSION} Admin"
admin.site.site_title = f"{settings.SITE_NAME} v{settings.VERSION} Admin"


def redirect_to_docs(request: HttpRequest) -> HttpResponseRedirect:
    """Redirect to the API documentation."""
    return redirect(reverse("api:openapi-view"))


urlpatterns = [
    path("api/", api.urls),
    # Always mounted; every route inside gates itself on the signing key (ADR-0008), so the
    # provider being off is a 404 rather than an absent URLconf.
    path("", include("oauth.urls")),
    path("google_sso/", include("django_google_sso.urls", namespace="django_google_sso")),
    # Prometheus metrics endpoint. Caddy returns 404 on the public domain.
    # Same route name as django_prometheus, which the alert rules exclude by view name.
    path("metrics", metrics_view, name="prometheus-django-metrics"),
    # MCP (JSON-RPC over POST). No trailing slash: APPEND_SLASH only redirects when the slashless path does not resolve.
    path("mcp", mcp_view, name="mcp"),
    # The API host has no page, but browsers and MCP hosts ask it for a favicon (#1761).
    path("favicon.ico", RedirectView.as_view(url=f"/{settings.STATIC_URL.strip('/')}/mcp/favicon.ico", permanent=True)),
]

if settings.ADMIN_URL:  # pragma: no cover
    urlpatterns.insert(1, path(settings.ADMIN_URL, admin.site.urls))

if settings.DEBUG:
    urlpatterns.insert(1, path("", redirect_to_docs, name="redirect_to_docs"))
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)


if settings.SILK_PROFILER:
    urlpatterns += [path("silk/", include("silk.urls", namespace="silk"))]
