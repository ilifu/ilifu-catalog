"""App configuration for the software-request app."""

from __future__ import annotations

from django.apps import AppConfig


class RequestsAppConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'ilifu_catalog.requests_app'
    label = 'requests_app'
    verbose_name = 'Software Requests'
