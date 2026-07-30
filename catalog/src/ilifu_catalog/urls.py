"""URL configuration for the ilifu Software Catalog.

The screens are mounted at the root — `/`, `/request`, `/admin/scan` — not
under a `/software` prefix. The application is the whole of what this
hostname serves, so a prefix would name the site inside itself; the two
places a prefix still earns its keep are `/api/` and `/oidc/`, which are
machine and protocol surfaces rather than screens.
"""

from django.conf import settings
from django.urls import URLPattern, URLResolver, include, path

from ilifu_catalog.accounts.views import set_theme
from ilifu_catalog.software.api import api
from ilifu_catalog.software.views_admin import (
    admin_category_rule_delete,
    admin_category_rules,
    admin_domain_create,
    admin_domain_delete,
    admin_domain_update,
    admin_recategorise,
    admin_request_update,
    admin_rescan,
    admin_scan,
    admin_scan_root_create,
    admin_scan_root_update,
)
from ilifu_catalog.software.views_catalog import (
    catalog_categorise,
    catalog_detail,
    catalog_results,
)
from ilifu_catalog.software.views_manpage import manpage_raw
from ilifu_catalog.software.views_public import software_route
from ilifu_catalog.views import healthz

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
    path('', software_route, name='software_list'),
    # The one preference a signed-in user can set. Mounted here with the
    # screens rather than under `oidc/`, because it is a product preference
    # that happens to be stored on the auth app's profile — nothing about it
    # is part of the OIDC flow.
    path('preferences', set_theme, name='set_theme'),
    # The catalog screen's two htmx fragment endpoints, split by what each
    # one must NOT disturb: `results` re-renders the left column and cannot
    # reach the detail pane, `detail` re-renders the detail pane and brings
    # the left column along out-of-band. See
    # `ilifu_catalog.software.views_catalog`'s module docstring.
    path('results', catalog_results, name='catalog_results'),
    path('detail', catalog_detail, name='catalog_detail'),
    # The detail pane's admin-only `categorise as` control. Admin-gated but a
    # catalog-screen route, not an `admin/` one: it renders the catalog screen
    # back, and `admin/scan`'s own rules panel remains where general patterns
    # are edited.
    path('categorise', catalog_categorise, name='catalog_categorise'),
    # The man reader's `view raw roff ↗`. Login-gated like the screen it is
    # reached from — see `ilifu_catalog.software.views_manpage`.
    path('manpage/<int:manpage_id>/raw', manpage_raw, name='manpage_raw'),
    # M5's request screen, its own app (`requests_app`) — mounted at the root
    # alongside the fragment routes above, so its resolved paths are
    # `/request` and `/request/name-check` with no trailing slash, matching
    # every other route here.
    path('', include('ilifu_catalog.requests_app.urls')),
    # M6's admin screen and the endpoints its controls post to. Every one of
    # them is gated in the view with `accounts.permissions.admin_required` —
    # the gate is the view's, not the URLconf's, so a route cannot be
    # reachable ungated by being mounted somewhere else later. `admin/` here
    # is the product's own admin screen and has nothing to do with
    # `django.contrib.admin`, which this project never mounts.
    path('admin/scan', admin_scan, name='admin_scan'),
    path('admin/scan/roots', admin_scan_root_create, name='admin_scan_root_create'),
    path(
        'admin/scan/roots/<int:root_id>',
        admin_scan_root_update,
        name='admin_scan_root_update',
    ),
    path('admin/scan/rescan', admin_rescan, name='admin_rescan'),
    path(
        'admin/requests/<int:request_id>',
        admin_request_update,
        name='admin_request_update',
    ),
    path('admin/rules', admin_category_rules, name='admin_category_rules'),
    path(
        'admin/rules/<int:rule_id>/delete',
        admin_category_rule_delete,
        name='admin_category_rule_delete',
    ),
    path('admin/recategorise', admin_recategorise, name='admin_recategorise'),
    # Domains — the other half of the Category mapping panel. Until these
    # existed a Domain could only be created by a data migration.
    path('admin/domains', admin_domain_create, name='admin_domain_create'),
    path('admin/domains/<int:domain_id>', admin_domain_update, name='admin_domain_update'),
    path(
        'admin/domains/<int:domain_id>/delete',
        admin_domain_delete,
        name='admin_domain_delete',
    ),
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
