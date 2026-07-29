"""App configuration for `devauth`.

`assert_debug_enabled` is the one check both this `AppConfig` and every view
in `views.py` call — a single, tested source of truth for "is it safe to run
right now", rather than the same `if not settings.DEBUG` sprinkled in
several places and drifting apart.
"""

from __future__ import annotations

from django.apps import AppConfig
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured


def assert_debug_enabled() -> None:
    """Raise `ImproperlyConfigured` unless `settings.DEBUG` is true.

    Called both from `DevAuthConfig.ready()` (so merely *listing* this app
    in `INSTALLED_APPS` under `DEBUG=False` fails Django at startup, before
    it ever serves a request) and from every view in `views.py` (so even a
    urlconf mistake that routes to these views directly — without the app
    being installed at all — still refuses to serve them). Neither guard
    alone is the whole story; together they mean there is no single
    settings edit that reopens this issuer in production.
    """
    if not settings.DEBUG:
        raise ImproperlyConfigured(
            'ilifu_catalog.devauth must never be enabled when DEBUG is False — it is a fake '
            'unauthenticated OIDC issuer that would let anyone mint themselves any identity, '
            'including ilifu-software-admin.'
        )


class DevAuthConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'ilifu_catalog.devauth'
    label = 'devauth'
    verbose_name = 'Development OIDC issuer'

    def ready(self) -> None:
        assert_debug_enabled()
