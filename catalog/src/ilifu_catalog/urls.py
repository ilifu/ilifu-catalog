"""URL configuration for the ilifu Software Catalog."""

from django.conf import settings
from django.urls import URLPattern, URLResolver, include, path

from ilifu_catalog.software.api import api
from ilifu_catalog.software.views_catalog import catalog_detail, catalog_results
from ilifu_catalog.software.views_manpage import manpage_raw
from ilifu_catalog.software.views_public import software_route
from ilifu_catalog.views import design_system_scaffold, healthz

# `api.urls` resolves to an `include()`-style tuple whose pattern list holds
# `URLResolver` entries (one per ninja router), not bare `URLPattern`s, so the
# list as a whole has to be typed widely enough to hold both.
urlpatterns: list[URLPattern | URLResolver] = [
    path('healthz', healthz, name='healthz'),
    path('api/', api.urls),
    path('oidc/', include('ilifu_catalog.accounts.urls')),
    # One route, two screens: `software_route` serves the anonymous public
    # list (Screen 3) or delegates to the authenticated M3 catalog screen —
    # see `ilifu_catalog.software.views_public`'s module docstring,
    # "Routing", for how the two stay decoupled.
    path('software', software_route, name='software_list'),
    # The catalog screen's two htmx fragment endpoints, split by what each
    # one must NOT disturb: `results` re-renders the left column and cannot
    # reach the detail pane, `detail` re-renders the detail pane and brings
    # the left column along out-of-band. See
    # `ilifu_catalog.software.views_catalog`'s module docstring.
    path('software/results', catalog_results, name='catalog_results'),
    path('software/detail', catalog_detail, name='catalog_detail'),
    # The man reader's `view raw roff ↗`. Login-gated like the screen it is
    # reached from — see `ilifu_catalog.software.views_manpage`.
    path('software/manpage/<int:manpage_id>/raw', manpage_raw, name='manpage_raw'),
    # M5's request screen, its own app (`requests_app`) — mounted under the
    # same `software/` prefix as the two fragment routes above so its
    # resolved paths are `/software/request` and
    # `/software/request/name-check` with no trailing slash, matching the
    # rest of this prefix.
    path('software/', include('ilifu_catalog.requests_app.urls')),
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
