"""ASGI entrypoint for the ilifu Software Catalog."""

import os

from django.core.asgi import get_asgi_application

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'ilifu_catalog.settings.dev')

application = get_asgi_application()
