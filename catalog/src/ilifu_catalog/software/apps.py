"""App configuration for the software-catalogue domain app."""

from __future__ import annotations

from django.apps import AppConfig


class SoftwareConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'ilifu_catalog.software'
    label = 'software'
    verbose_name = 'Software Catalog'
