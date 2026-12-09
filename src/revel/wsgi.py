"""WSGI config for revel project.

It exposes the WSGI callable as a module-level variable named ``application``.

For more information on this file, see
https://docs.djangoproject.com/en/5.2/howto/deployment/wsgi/
"""

import os

from django.core.wsgi import get_wsgi_application

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "revel.settings")

application = get_wsgi_application()

from mcp_server.tools import warm_if_enabled  # noqa: E402

warm_if_enabled()  # build the MCP tool schemas now, so the first tools/list is fast
