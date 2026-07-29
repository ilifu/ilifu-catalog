"""The public (anonymous) software list — Screen 3 of the handoff.

Purpose, verbatim from the handoff (`design_handoff_ilifu_software_catalog/README.md`,
"Public list (anonymous)"): show that the cluster has the software *without leaking
version inventory or documentation*. That is a security property, not a style
choice, and it holds structurally rather than by template discipline: this
module never imports or queries `Version`, `Binary` or `ManPage` at all. The
page shows a package name grouped by domain and nothing else — there is no
version count, no "Nv" pill, no man page reference, and no chip is a link (an
anonymous visitor cannot navigate anywhere that would expose a version, since
there is nowhere to navigate to). `test_public_list.py` asserts this directly
against a real rendered response rather than trusting the template alone.

Caching. The handoff calls this "a cacheable static page ... regenerated
nightly" — see `tasks_public.regenerate_public_list_cache`, the Celery beat
task that rebuilds the cache entries this module reads. `public_list` serves
straight from cache and only renders inline on a miss, so a cold cache (first
boot, a flushed Redis, the beat task not having run yet) is never a 500. A
miss also *repopulates* the cache with the same value the nightly task would
have written, gated by `PUBLIC_LIST_CACHE_TIMEOUT_SECONDS` — a safety net, not
the primary invalidation path, so a stuck beat schedule self-heals within a
day instead of serving a stale list indefinitely.

The cache is keyed per theme (`public_list_cache_key`), not by one shared key: the
rendered HTML bakes in `data-theme` on `<html>` (see `render_public_list_html`
building an unbound context, with no request in scope to resolve a theme from
per-visitor), so a single shared entry would serve every visitor whichever
theme happened to render first. The nightly task refreshes every theme.

Routing. `/software` is one route shared with the authenticated catalog
screen (M3): anonymous visitors get this view, signed-in visitors get the
catalog. `software_route` is the URL-mounted dispatcher that makes that
choice, resolving `ilifu_catalog.software.views_catalog.catalog_list` lazily
by name (`_catalog_list_view`) rather than importing it statically, so
neither module has to import the other. `public_list` is exposed separately
as a plain `HttpRequest -> HttpResponse` callable so the catalog screen's own
view could delegate to it directly for an anonymous request instead of
reimplementing this branch, if it ever needed to.
"""

from __future__ import annotations

from collections.abc import Callable
from importlib import import_module
from typing import TypedDict, cast

from django.core.cache import cache
from django.http import HttpRequest, HttpResponse
from django.template.loader import render_to_string
from django.urls import reverse

from ilifu_catalog.software.models import UNCATEGORISED_DOMAIN_SLUG, Domain
from ilifu_catalog.theming import DEFAULT_THEME, THEME_COOKIE_NAME, VALID_THEMES, resolve_theme

#: Prefix for the per-theme Redis cache key `tasks_public.py` writes and this
#: module reads. A named constant, not a string literal repeated at each call
#: site, so the writer and the reader can never drift on the key name.
PUBLIC_LIST_CACHE_KEY_PREFIX = 'ilifu_catalog.software.public_list.html'

#: How long a render-on-miss fallback keeps its own cache entry alive. See
#: the module docstring's "Caching" section — this is a safety net against a
#: stuck beat schedule, not the intended nightly refresh path, which is why
#: it is measured in hours rather than matching a "nightly" cadence exactly:
#: it only has to outlast the gap between one nightly run and the next.
PUBLIC_LIST_CACHE_TIMEOUT_SECONDS = 25 * 60 * 60

# NOTE: `docs` and `request an account` have no real destination yet — there
# is no docs site and no self-service account-request flow in this
# milestone (the handoff README doesn't specify one either; the hi-fi design
# itself uses placeholder `#docs`/`#account` anchors). Placeholders here for
# the same reason. Replace with real URLs once those exist.
_HEADER_NAV_LINKS: tuple[dict[str, str], ...] = (
    {'label': 'docs', 'url': '#docs'},
    {'label': 'request an account', 'url': '#account'},
)


class DomainGroup(TypedDict):
    """One rendered domain section: a name, a display count, and package names only."""

    name: str
    count: int
    package_names: list[str]


def _public_domain_groups() -> list[DomainGroup]:
    """Every domain except Uncategorised, with its packages' *names* only.

    Deliberately never touches `Version`: a `Package` row alone can never
    carry version data, which is what makes the "no version leak" property
    of this screen structural rather than something a template could get
    wrong.
    """
    domains = Domain.objects.exclude(slug=UNCATEGORISED_DOMAIN_SLUG).prefetch_related('packages')
    groups: list[DomainGroup] = []
    for domain in domains:
        package_names = [package.name for package in domain.packages.all()]
        groups.append(
            DomainGroup(name=domain.name, count=len(package_names), package_names=package_names)
        )
    return groups


def render_public_list_html(*, theme: str = DEFAULT_THEME) -> str:
    """Render the public list page to an HTML string for `theme`.

    No `HttpRequest` in scope on purpose: both the view (on a cache miss) and
    the nightly Celery task (`tasks_public.regenerate_public_list_cache`)
    call this, so there is exactly one rendering path for the cached
    artifact, not two that could quietly disagree about what "names only,
    nothing clickable" means. Rendered without `RequestContext`, so
    `{{ csrf_token }}` (used unconditionally by `base.html`'s `hx-headers`)
    resolves to an empty string rather than baking one session's real,
    per-request CSRF token into an entry every visitor's browser reads —
    harmless either way, since this page issues no non-GET htmx request, but
    an empty value is the less surprising thing to find cached.
    """
    context = {
        'theme': theme if theme in VALID_THEMES else DEFAULT_THEME,
        'header_nav_links': _HEADER_NAV_LINKS,
        'header_action': {
            'label': 'Sign in with ilifu',
            'url': reverse('oidc_authentication_init'),
        },
        'sign_in_url': reverse('oidc_authentication_init'),
        'domain_groups': _public_domain_groups(),
    }
    return render_to_string('software/public_list.html', context)


def public_list_cache_key(theme: str) -> str:
    """The per-theme Redis cache key this view reads and `tasks_public.py` writes."""
    return f'{PUBLIC_LIST_CACHE_KEY_PREFIX}:{theme}'


def public_list(request: HttpRequest) -> HttpResponse:
    """Serve the public list for `theme`, from cache, rendering inline on a miss.

    The plain `HttpRequest -> HttpResponse` callable named in the module
    docstring's "Routing" section — the authenticated catalog screen (M3)
    can import and call this directly for its own anonymous branch instead
    of reimplementing it.
    """
    cookie_theme = request.COOKIES.get(THEME_COOKIE_NAME)
    theme = resolve_theme(None, cookie_theme)

    html = cache.get(public_list_cache_key(theme))
    if html is None:
        html = render_public_list_html(theme=theme)
        cache.set(public_list_cache_key(theme), html, PUBLIC_LIST_CACHE_TIMEOUT_SECONDS)
    return HttpResponse(html)


def _catalog_list_view() -> Callable[[HttpRequest], HttpResponse] | None:
    """The authenticated M3 catalog view, resolved lazily and by name.

    Not a static `from ilifu_catalog.software.views_catalog import
    catalog_list` on purpose: that would make this module (M2) import M3's,
    the reverse of the dependency the handoff draws between them (M2 owns
    the shared `/software` route; M3 is the one delegated to). Resolving by
    name instead means `software_route` never raises or 500s for an
    authenticated visitor even in the window before `views_catalog` exists —
    it falls back to the anonymous-safe `public_list` instead — which is
    exactly how this behaved for the whole time M2 shipped ahead of M3.
    """
    try:
        module = import_module('ilifu_catalog.software.views_catalog')
    except ImportError:
        return None
    catalog_list = getattr(module, 'catalog_list', None)
    if not callable(catalog_list):
        return None
    return cast('Callable[[HttpRequest], HttpResponse]', catalog_list)


def software_route(request: HttpRequest) -> HttpResponse:
    """`/software`: the public list when anonymous, the catalog when signed in.

    See the module docstring's "Routing" section. Registered against the
    `software_list` URL name in `urls.py`.
    """
    if not request.user.is_authenticated:
        return public_list(request)
    catalog_list = _catalog_list_view()
    if catalog_list is None:
        return public_list(request)
    return catalog_list(request)
