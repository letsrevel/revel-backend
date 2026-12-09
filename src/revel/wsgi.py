"""WSGI config for revel project.

It exposes the WSGI callable as a module-level variable named ``application``.

For more information on this file, see
https://docs.djangoproject.com/en/5.2/howto/deployment/wsgi/
"""

import os

from django.core.wsgi import get_wsgi_application

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "revel.settings")

application = get_wsgi_application()

from django.conf import settings  # noqa: E402

if settings.MCP_ENABLED:
    from mcp_server import tools

    tools.warm()  # build the MCP tool schemas now, so the first tools/list is fast
