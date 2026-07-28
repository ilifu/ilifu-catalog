"""URL configuration for the ilifu Software Catalog."""

from django.conf import settings
from django.urls import URLPattern, URLResolver, include, path

from ilifu_catalog.software.api import api
from ilifu_catalog.views import design_system_scaffold, healthz

# `api.urls` resolves to an `include()`-style tuple whose pattern list holds
# `URLResolver` entries (one per ninja router), not bare `URLPattern`s, so the
# list as a whole has to be typed widely enough to hold both.
urlpatterns: list[URLPattern | URLResolver] = [
    path('healthz', healthz, name='healthz'),
    path('api/', api.urls),
    path('oidc/', include('ilifu_catalog.accounts.urls')),
    # NOTE: scaffolding for the UI-foundation milestone — see the NOTE on
    # `design_system_scaffold` in views.py. Remove once a real screen exists.
    path('_design-system', design_system_scaffold, name='design_system_scaffold'),
]


def _devauth_urlpatterns(*, debug: bool) -> list[URLPattern | URLResolver]:
    """The routes for devauth's fake OIDC issuer, or none at all.

    A plain function of `debug` rather than an inline `if settings.DEBUG:`
    below, so the mounting *decision* is directly testable without needing
    to reload this module under different settings — see `test_devauth.py`.
    devauth itself is never reachable in a process that boots with
    `DEBUG=False` (both `compose.prod.yaml` and `settings.prod` guarantee
    that), so this is what actually keeps it out of production — `devauth`'s
    own internal per-request check (`views._require_debug`) is the second,
    independent guard, not the only one.
    """
    if not debug:
        return []
    return [path('dev-oidc/', include('ilifu_catalog.devauth.urls'))]


urlpatterns += _devauth_urlpatterns(debug=settings.DEBUG)
