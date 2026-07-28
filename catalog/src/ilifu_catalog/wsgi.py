"""WSGI entrypoint for the ilifu Software Catalog."""

import os

from django.core.wsgi import get_wsgi_application

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'ilifu_catalog.settings.dev')

application = get_wsgi_application()
