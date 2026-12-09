"""ASGI config for revel project.

It exposes the ASGI callable as a module-level variable named ``application``.

For more information on this file, see
https://docs.djangoproject.com/en/5.2/howto/deployment/asgi/
"""

import os

from django.core.asgi import get_asgi_application

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "revel.settings")

application = get_asgi_application()

from mcp_server.tools import warm_if_enabled  # noqa: E402

warm_if_enabled()  # build the MCP tool schemas now, so the first tools/list is fast
