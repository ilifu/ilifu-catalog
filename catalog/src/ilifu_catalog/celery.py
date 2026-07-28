"""Celery application for the ilifu Software Catalog."""

import os

from celery import Celery  # type: ignore[import-untyped]  # celery ships no py.typed marker

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'ilifu_catalog.settings.dev')

app = Celery('ilifu_catalog')
app.config_from_object('django.conf:settings', namespace='CELERY')
app.autodiscover_tasks()
