"""The catalog screen — screen 1 of the handoff design, for signed-in users.

## The two modes, and why they are structural here

The design's central idea is that the left column has two modes — a domain
accordion while the search box is empty, a result list once it is not — and
that flipping between them changes *nothing else* on the page, so the detail
pane never loses what it was showing. Three things make that true by
construction rather than by care:

1. The mode is decided in exactly one place, `_left_pane`, and rendered by
   exactly one template, `partials/_left_body.html`, whose single
   `{% if %}` picks between `_left_browse.html` and `_left_search.html`.
   Both the full page and the fragment endpoint go through it, so a pasted
   URL and a live keystroke cannot disagree.
2. `catalog_results` — the endpoint every query, chip and accordion click
   hits — renders `partials/results_response.html`, which does not include
   `_detail.html` transitively. The detail pane is not merely left alone by
   that response; it cannot appear in it at all.
3. The two panes are siblings in the DOM, not nested, so the left column's
   swap target (`#catalog-left-body`) has no path to the detail pane.

## URL state

`q`, `src`, `has_man`, `domain`, `pkg`, `version`, `tab` and `man` all live in
the query string — the handoff calls this out explicitly so a search or a man
page can be pasted into a support ticket. Every fragment response therefore
carries an `HX-Push-Url` header built from the *resolved* state, so the
address bar always shows a URL that reproduces exactly what is on screen,
with unknown or defaulted values normalised away.

The selection cascade the design specifies ("selecting a package resets
version to newest, man page to the first available, and the tab to man
pages"; "selecting a version resets the selected man page") is not
implemented as imperative resets. It is encoded in *which parameters each
link carries*: a package link simply omits `version` and `man`, and
resolution then falls back to newest and first. There is no code path where a
reset can be forgotten, because there is no reset code.

## Where this screen is mounted

`/` is one route serving two audiences, and the M2 public list owns
the dispatcher (`views_public.software_route`): it serves anonymous visitors
itself and delegates to `catalog_list` below for signed-in ones. That name is
the contract between the two milestones — this module exports it, that one
resolves it lazily — so neither has to import the other. The two fragment
routes (`/results`, `/detail`) are this screen's own.

## How the pieces talk to each other

Two fragment endpoints, distinguished by what must not be disturbed:

- `catalog_results` — left column only. Primary target `#catalog-left-body`.
- `catalog_detail` — the detail pane, plus an out-of-band swap of the left
  column so the selected-row highlight follows the selection.

Every link carries the whole state *except* `q` in its own `hx-get` query
string, and pulls `q` from the live input with `hx-include="#catalog-query"`.
That split is deliberate: the two sources are disjoint, so htmx never merges
two values for one key (where the included, stale one would win), and a
version pill clicked mid-keystroke still keeps what the user has typed.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final
from urllib.parse import urlencode

from django.conf import settings
from django.db.models import Count, Exists, Max, OuterRef, QuerySet
from django.http import HttpRequest, HttpResponse
from django.shortcuts import render
from django.urls import reverse
from django.utils.timesince import timesince

from ilifu_catalog.accounts.permissions import admin_nav_links, login_required
from ilifu_catalog.software import detail_panels
from ilifu_catalog.software import search as search_layer
from ilifu_catalog.software.models import (
    Binary,
    Domain,
    LibraryEcosystem,
    ManPage,
    Package,
    ScanRoot,
    SoftwareKind,
    Version,
    version_sort_key,
)
from ilifu_catalog.theming import account_menu_context, theme_for_request

#: URL name of the shared root route, mounted by the M2 public list
#: (see the module docstring's "Where this screen is mounted"). Every
#: canonical, pasteable URL this screen builds points at it.
CATALOG_ROUTE: Final[str] = 'software_list'

#: URL name of M5's request screen — the target of the header's
#: `request software` link and of the empty state's `request it →` button.
#: This was a literal path with a TODO while that route was
#: unmounted; it exists now, so the path is resolved rather than repeated.
REQUEST_FORM_ROUTE: Final[str] = 'software_request'

# TODO: the ilifu documentation site's real URL is not recorded anywhere in
# the handoff (the prototype links `#docs`). Point this at it once known.
DOCS_URL: Final[str] = '#docs'

#: The tabs of the detail pane, in the design's order. `man` is the default:
#: selecting a package resets to it.
#:
#: NOTE: `libraries` is a fifth tab where the handoff specifies four. It has
#: to be a tab rather than a section of `environment` because a library search
#: hit must land somewhere addressable — `tab` is URL state that
#: `HX-Push-Url` carries, a scroll position is not — and because 179 R
#: libraries appended to `environment` would push the two blocks that tab
#: exists for below a scroll. Flagged for design sign-off.
TAB_MAN: Final[str] = 'man'
TAB_LIBRARIES: Final[str] = 'libs'
TABS: Final[tuple[tuple[str, str], ...]] = (
    (TAB_MAN, 'man pages'),
    ('bin', 'binaries'),
    (TAB_LIBRARIES, 'libraries'),
    ('env', 'environment'),
    ('prov', 'provenance'),
)
_TAB_KEYS: Final[frozenset[str]] = frozenset(key for key, _ in TABS)

#: The design's "Max 14 results" for the left pane in search mode.
RESULT_LIMIT: Final[int] = 14

#: `search()` limits *before* this module collapses per-version hits into one
#: row, so asking it for exactly `RESULT_LIMIT` would let one binary installed
#: in fourteen versions crowd out every other answer. Asking for more and
#: collapsing first keeps the fourteen rows fourteen distinct things; the
#: multiplier bounds how many versions of one thing the collapse can absorb
#: before the list starts to look short.
#:
#: Raised from 4 to 8 when libraries became searchable: the real worst case is
#: no longer a handful of installed versions but nineteen — `pip`, `ipython`
#: and `Pygments` are each installed in all nineteen pythons on the cluster,
#: and an R library typically sits in all six Rs.
_VERSION_OVERSAMPLE: Final[int] = 8

#: How many packages an open domain shows before deferring to `show all N →`.
#: The design shows a short preview under each open domain and a link out;
#: a domain in the real catalogue can hold several hundred packages.
DOMAIN_PREVIEW_LIMIT: Final[int] = 8

_TRUE_VALUES: Final[frozenset[str]] = frozenset({'1', 'true', 'on', 'yes'})

# Query-string keys. Named once so the resolver, the URL builder and the
# hidden form-state partial cannot drift apart.
_KEY_QUERY: Final[str] = 'q'
_KEY_SOURCE: Final[str] = 'src'
_KEY_HAS_MAN: Final[str] = 'has_man'
_KEY_DOMAIN: Final[str] = 'domain'
_KEY_DOMAIN_ALL: Final[str] = 'domain_all'
_KEY_PACKAGE: Final[str] = 'pkg'
_KEY_VERSION: Final[str] = 'version'
_KEY_TAB: Final[str] = 'tab'
_KEY_MAN: Final[str] = 'man'


# --------------------------------------------------------------------------
# state
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class CatalogState:
    """Every piece of screen state the handoff requires to live in the URL.

    Always the *resolved* state, never the raw query string: an unknown
    domain slug, a version that is not installed, a man page that this
    version does not carry and an unrecognised tab have all already been
    replaced by their fallbacks by the time an instance exists. That is what
    lets `canonical_url` be trusted as "the URL that reproduces this screen".
    """

    query: str
    source: str
    has_man_only: bool
    open_domain: str
    domain_all: bool
    package_slug: str
    version: str
    tab: str
    man: str

    @property
    def mode(self) -> str:
        """`search` once the query is non-empty, `browse` while it is empty."""
        return 'search' if self.query else 'browse'


@dataclass(frozen=True)
class Link:
    """One navigable target, as both a real URL and an htmx fragment URL.

    `href` carries the complete state so the link works without JavaScript
    and survives being copied into a support ticket. `fragment` deliberately
    omits `q`, which htmx picks up from the live search input instead — see
    the module docstring.
    """

    href: str
    fragment: str


@dataclass(frozen=True)
class Chip:
    key: str
    label: str
    active: bool
    link: Link


@dataclass(frozen=True)
class PackageRow:
    slug: str
    name: str
    source_tag: str
    version_label: str
    selected: bool
    link: Link


@dataclass(frozen=True)
class DomainRow:
    slug: str
    name: str
    count: int
    is_open: bool
    caret: str
    link: Link
    packages: tuple[PackageRow, ...]
    show_all: bool
    show_all_label: str
    show_all_link: Link


@dataclass(frozen=True)
class ResultRow:
    name: str
    kind: str
    meta: str
    blurb: str
    selected: bool
    link: Link


@dataclass(frozen=True)
class LeftPane:
    """Everything `partials/_left_body.html` needs, in either mode."""

    mode: str
    query: str
    chips: tuple[Chip, ...]
    scope_label: str
    clear_link: Link
    domains: tuple[DomainRow, ...]
    results_label: str
    results: tuple[ResultRow, ...]
    empty_title: str
    request_url: str


@dataclass(frozen=True)
class VersionPill:
    label: str
    active: bool
    link: Link


@dataclass(frozen=True)
class TabLink:
    key: str
    label: str
    active: bool
    link: Link


@dataclass(frozen=True)
class DetailPane:
    """The detail pane's header, its tab bar, and the one panel below them.

    `version_id`, `tab` and `man` were the M4 seam. `panel` is what came
    through it: exactly one of the four panel objects, built by
    `software.detail_panels`, which owns everything under the tab bar.
    """

    breadcrumb: str
    package_name: str
    source_label: str
    blurb: str
    versions: tuple[VersionPill, ...]
    version_note: str
    load_line: str
    tabs: tuple[TabLink, ...]
    version_id: int
    version_label: str
    tab: str
    man: str
    panel: detail_panels.TabPanel


# --------------------------------------------------------------------------
# routes
# --------------------------------------------------------------------------


@login_required
def catalog_list(request: HttpRequest) -> HttpResponse:
    """The whole screen, for a fresh load or a pasted URL.

    Named `catalog_list` because `views_public.software_route` resolves that
    attribute by name to serve `/` for a signed-in visitor. Still
    `login_required` in its own right: the gate belongs to the screen, not
    to whoever happens to be dispatching to it.
    """
    state = _resolve_state(request)
    return render(request, 'software/catalog.html', _screen_context(request, state))


@login_required
def catalog_results(request: HttpRequest) -> HttpResponse:
    """The left column alone — search, filter chips and the domain accordion.

    Structurally incapable of touching the detail pane: the template it
    renders does not include `_detail.html`, transitively or otherwise.
    """
    state = _resolve_state(request)
    context = {'state': state, 'left': _left_pane(state)}
    return _with_push_url(
        render(request, 'software/partials/results_response.html', context), state
    )


@login_required
def catalog_detail(request: HttpRequest) -> HttpResponse:
    """The detail pane, plus an out-of-band refresh of the left column.

    The left column comes along because selection highlighting lives there:
    re-rendering it unconditionally costs one bounded query and makes a
    stale highlight impossible, which is worth more than the saving.
    """
    state = _resolve_state(request)
    context = {'state': state, 'left': _left_pane(state), 'detail': _detail_pane(state)}
    return _with_push_url(render(request, 'software/partials/detail_response.html', context), state)


def _with_push_url(response: HttpResponse, state: CatalogState) -> HttpResponse:
    """Tell htmx to show the canonical URL for the state just rendered."""
    response['HX-Push-Url'] = _canonical_url(state)
    return response


def _screen_context(request: HttpRequest, state: CatalogState) -> dict[str, object]:
    return {
        'theme': theme_for_request(request),
        'state': state,
        'left': _left_pane(state),
        'detail': _detail_pane(state),
        **_header_context(request),
    }


def _header_context(request: HttpRequest) -> dict[str, object]:
    """Context for the shared `partials/app_header.html`."""
    username = request.user.get_username()
    return {
        'header_stats': _index_stats(),
        'header_nav_links': [
            {'label': 'request software', 'url': reverse(REQUEST_FORM_ROUTE)},
            *admin_nav_links(request),
            {'label': 'docs', 'url': DOCS_URL},
            {'label': 'support', 'url': f'mailto:{_support_email()}'},
        ],
        'header_user': {'initials': _initials(username), 'username': username},
        **account_menu_context(request),
    }


def _support_email() -> str:
    """`settings.SUPPORT_EMAIL`, read through `getattr` for django-stubs' sake.

    django-stubs types `django.conf.settings` against Django's own
    `global_settings`, and this project's settings modules build their
    namespace with `globals().update(django_settings_from(...))` — nothing
    static for the plugin to read — so any project-defined setting is an
    error however real it is. `SUPPORT_EMAIL` is set on every environment
    (`settings/base.py`, from the environment variable of the same name).
    The ignore is narrowed to this one accessor rather than repeated at each
    call site.
    """
    return str(settings.SUPPORT_EMAIL)  # type: ignore[misc]


def _initials(username: str) -> str:
    """`n.mokoena` -> `nm`; the design's 10px avatar holds two characters."""
    parts = [part for part in username.replace('_', '.').replace('-', '.').split('.') if part]
    return ''.join(part[0] for part in parts[:2]).lower() or username[:2].lower()


def _index_stats() -> str:
    """The header's "N packages · M binaries · scanned … ago" line."""
    package_count = Package.objects.count()
    binary_count = Binary.objects.count()
    last_scanned = ScanRoot.objects.aggregate(latest=Max('last_scanned'))['latest']
    scanned = f'scanned {timesince(last_scanned)} ago' if last_scanned else 'never scanned'
    return (
        f'{package_count:,} package{"" if package_count == 1 else "s"} · '
        f'{binary_count:,} binar{"y" if binary_count == 1 else "ies"} · {scanned}'
    )


# --------------------------------------------------------------------------
# state resolution
# --------------------------------------------------------------------------


def _resolve_state(request: HttpRequest) -> CatalogState:
    """Turn a raw query string into resolved, self-consistent screen state.

    Every fallback here is also the mechanism behind the design's selection
    cascade: a link that omits `version` gets the newest one, a link that
    omits `man` gets the first. Nothing resets anything imperatively.
    """
    params = request.GET
    query = params.get(_KEY_QUERY, '').strip()
    source = params.get(_KEY_SOURCE, '')
    if source not in {SoftwareKind.MODULE, SoftwareKind.CONTAINER}:
        source = search_layer.ALL_SOURCES

    package = _resolve_package(params.get(_KEY_PACKAGE, ''))
    version = _resolve_version(package, params.get(_KEY_VERSION, ''))
    tab = params.get(_KEY_TAB, '')

    return CatalogState(
        query=query,
        source=source,
        has_man_only=params.get(_KEY_HAS_MAN, '').lower() in _TRUE_VALUES,
        open_domain=_resolve_domain_slug(params.get(_KEY_DOMAIN, '')),
        domain_all=params.get(_KEY_DOMAIN_ALL, '').lower() in _TRUE_VALUES,
        package_slug=package.slug if package else '',
        version=version.version if version else '',
        tab=tab if tab in _TAB_KEYS else TAB_MAN,
        man=_resolve_man_name(version, params.get(_KEY_MAN, '')),
    )


def _resolve_domain_slug(requested_slug: str) -> str:
    if requested_slug and Domain.objects.filter(slug=requested_slug).exists():
        return requested_slug
    return ''


def _resolve_package(requested_slug: str) -> Package | None:
    """The named package, else the first by name, else nothing at all.

    The fallback is deliberately independent of which domain is open: the
    accordion's own requests only swap the left column, so a fallback that
    moved with the open domain would make the pushed URL disagree with the
    detail pane that is still on screen.
    """
    packages = Package.objects.select_related('domain')
    if requested_slug:
        package = packages.filter(slug=requested_slug).first()
        if package is not None:
            return package
    return packages.order_by('name').first()


def _resolve_version(package: Package | None, requested_version: str) -> Version | None:
    if package is None:
        return None
    versions = package.versions.all()
    if requested_version:
        named = versions.filter(version=requested_version).first()
        if named is not None:
            return named
    # `Version.Meta.ordering` is `['package', '-sort_key']` — newest first.
    return versions.first()


def _resolve_man_name(version: Version | None, requested_name: str) -> str:
    if version is None:
        return ''
    manpages = version.manpages.all()
    if requested_name and manpages.filter(name=requested_name).exists():
        return requested_name
    first = manpages.first()
    return first.name if first else ''


# --------------------------------------------------------------------------
# URL building
# --------------------------------------------------------------------------


def _params_for(state: CatalogState, **overrides: str) -> dict[str, str]:
    """The canonical query parameters for `state`, with `overrides` applied.

    Empty values are dropped, and a value equal to its default is treated as
    empty — that is what keeps `/` itself the URL of the unmodified
    screen, and what makes "omit the parameter" the way a link expresses a
    reset.
    """
    params = {
        _KEY_QUERY: state.query,
        _KEY_SOURCE: state.source,
        _KEY_HAS_MAN: '1' if state.has_man_only else '',
        _KEY_DOMAIN: state.open_domain,
        _KEY_DOMAIN_ALL: '1' if state.domain_all else '',
        _KEY_PACKAGE: state.package_slug,
        _KEY_VERSION: state.version,
        _KEY_TAB: state.tab,
        _KEY_MAN: state.man,
    }
    params.update(overrides)
    if params[_KEY_SOURCE] == search_layer.ALL_SOURCES:
        params[_KEY_SOURCE] = ''
    if params[_KEY_TAB] == TAB_MAN:
        params[_KEY_TAB] = ''
    return {key: value for key, value in params.items() if value}


def _url(route_name: str, params: dict[str, str]) -> str:
    path = reverse(route_name)
    return f'{path}?{urlencode(params)}' if params else path


def _canonical_url(state: CatalogState) -> str:
    return _url(CATALOG_ROUTE, _params_for(state))


def _link(state: CatalogState, fragment_route: str, **overrides: str) -> Link:
    params = _params_for(state, **overrides)
    fragment_params = {key: value for key, value in params.items() if key != _KEY_QUERY}
    return Link(href=_url(CATALOG_ROUTE, params), fragment=_url(fragment_route, fragment_params))


def _left_link(state: CatalogState, **overrides: str) -> Link:
    return _link(state, 'catalog_results', **overrides)


def _detail_link(state: CatalogState, **overrides: str) -> Link:
    return _link(state, 'catalog_detail', **overrides)


def _select_package_link(
    state: CatalogState, slug: str, version: str = '', tab: str = TAB_MAN
) -> Link:
    """Selecting a package resets version to newest, man to first, tab to man pages.

    Expressed by omission: `version` and `man` are cleared and `tab` is set
    back to its default, so `_params_for` drops all three and `_resolve_state`
    falls back.

    Two documented exceptions, and both are the result row keeping its own
    promise. A binary hit passes the version it named, since the row already
    told the user which one provides that binary. A library hit passes the
    libraries tab as well — landing a click on `numpy` at `man pages (0)`
    would hide the very thing that was clicked.
    """
    return _detail_link(state, pkg=slug, version=version, man='', tab=tab)


# --------------------------------------------------------------------------
# left pane
# --------------------------------------------------------------------------


def _left_pane(state: CatalogState) -> LeftPane:
    """Build both modes' data. The template picks one; this decides which."""
    is_search = state.mode == 'search'
    results = _result_rows(state) if is_search else ()
    open_domain_name = _open_domain_name(state)
    plural = '' if len(results) == 1 else 's'

    return LeftPane(
        mode=state.mode,
        query=state.query,
        chips=_chips(state),
        scope_label=f'browsing {open_domain_name}' if open_domain_name and not is_search else '',
        clear_link=_left_link(state, q='', domain='', domain_all=''),
        domains=() if is_search else _domain_rows(state),
        results_label=f'{len(results)} result{plural} for "{state.query}"',
        results=results,
        empty_title=f'No software matching "{state.query}"' if is_search and not results else '',
        request_url=f'{reverse(REQUEST_FORM_ROUTE)}?{urlencode({"name": state.query})}',
    )


def _open_domain_name(state: CatalogState) -> str:
    if not state.open_domain:
        return ''
    domain = Domain.objects.filter(slug=state.open_domain).first()
    return domain.name if domain else ''


def _chips(state: CatalogState) -> tuple[Chip, ...]:
    """`all sources` / `module` / `container` single-select, plus `has man`."""
    source_chips = tuple(
        Chip(
            key=key,
            label=label,
            active=state.source == key,
            link=_left_link(state, src=key),
        )
        for key, label in (
            (search_layer.ALL_SOURCES, 'all sources'),
            (SoftwareKind.MODULE, 'module'),
            (SoftwareKind.CONTAINER, 'container'),
        )
    )
    return (
        *source_chips,
        Chip(
            key=_KEY_HAS_MAN,
            label='has man',
            active=state.has_man_only,
            link=_left_link(state, has_man='' if state.has_man_only else '1'),
        ),
    )


def _filtered_packages(state: CatalogState) -> QuerySet[Package]:
    """Packages surviving the filter chips.

    # NOTE: the chips filter browse mode as well as search mode. The
    # prototype applies them only to its result list, but the chip row sits
    # above both modes and stays visible in browse — a visible control that
    # silently does nothing in one of two modes is worse than the small
    # divergence, and the handoff describes them as filters on the catalogue
    # rather than on the search.
    """
    packages = Package.objects.all()
    if state.source != search_layer.ALL_SOURCES:
        packages = packages.filter(source=state.source)
    if state.has_man_only:
        # NOTE: `Exists()`, not `.filter(versions__manpages__isnull=False)`.
        # The join form multiplies a package's rows by its man pages, and that
        # contaminates the `Count('versions')` annotation `_domain_packages`
        # adds downstream: a package with three versions, one of them
        # documented, reported `1v` instead of `3v` whenever the chip was on.
        # The design reads that number off `x.versions.length` with no filter
        # applied, so it is an inventory fact, not a filtered one. A
        # correlated subquery leaves the row count alone, which is also why
        # `.distinct()` is no longer needed here.
        packages = packages.filter(Exists(ManPage.objects.filter(version__package=OuterRef('pk'))))
    return packages


def _domain_rows(state: CatalogState) -> tuple[DomainRow, ...]:
    """One accordion row per domain, single-open, with the open one expanded."""
    # NOTE: `.order_by()` with no arguments is load-bearing, not tidying.
    # `Package.Meta.ordering` is `['name']`, and Django appends every
    # ordering field to the GROUP BY of a `.values().annotate()` aggregate —
    # so without clearing it this groups by (domain, name) and every domain
    # reports a count of 1. Confirmed against Postgres, not assumed.
    counts = {
        row['domain']: row['total']
        for row in _filtered_packages(state)
        .order_by()
        .values('domain')
        .annotate(total=Count('pk', distinct=True))
    }
    rows = []
    for domain in Domain.objects.all():
        is_open = domain.slug == state.open_domain
        count = counts.get(domain.pk, 0)
        packages = _domain_packages(state, domain) if is_open else ()
        rows.append(
            DomainRow(
                slug=domain.slug,
                name=domain.name,
                count=count,
                is_open=is_open,
                caret='▾' if is_open else '▸',
                # Clicking the open domain closes it: single-open accordion.
                link=_left_link(state, domain='' if is_open else domain.slug, domain_all=''),
                packages=packages,
                # NOTE: the design draws `show all N →` unconditionally, but
                # its sample data always has far more packages than the
                # handful it lists. A real domain often has fewer than
                # `DOMAIN_PREVIEW_LIMIT`, where the link would be a control
                # that visibly does nothing, so it is drawn only when there
                # is genuinely more to show.
                show_all=len(packages) < count,
                show_all_label=f'show all {count} →',
                show_all_link=_left_link(state, domain=domain.slug, domain_all='1'),
            )
        )
    return tuple(rows)


def _domain_packages(state: CatalogState, domain: Domain) -> tuple[PackageRow, ...]:
    packages = (
        _filtered_packages(state)
        .filter(domain=domain)
        .annotate(version_total=Count('versions', distinct=True))
        .order_by('name')
    )
    if not state.domain_all:
        packages = packages[:DOMAIN_PREVIEW_LIMIT]
    return tuple(
        PackageRow(
            slug=package.slug,
            name=package.name,
            source_tag='mod' if package.source == SoftwareKind.MODULE else 'sif',
            version_label=f'{package.version_total}v',
            selected=package.slug == state.package_slug,
            link=_select_package_link(state, package.slug),
        )
        for package in packages
    )


def _result_rows(state: CatalogState) -> tuple[ResultRow, ...]:
    """Search results, packages and binaries interleaved by rank.

    A binary hit is a first-class row, not a package attribute: its kind tag
    reads `binary`, its meta names the package/version that provides it, and
    selecting it opens that package **at that version** — the row has just
    told the user which version carries the binary, so landing anywhere else
    would contradict it.
    """
    result = search_layer.search(
        state.query,
        source=state.source,
        has_man_only=state.has_man_only,
        limit=RESULT_LIMIT * _VERSION_OVERSAMPLE,
        # This screen draws no facet counts — the design's filter chips are
        # plain on/off controls with no "(12)" beside them — and this call
        # runs on every keystroke. Leaving them on cost eight unbounded
        # `COUNT(*)` queries per fragment for a number nothing renders.
        with_facets=False,
    )
    rows = []
    for hit in _collapse_version_duplicates(result.hits)[:RESULT_LIMIT]:
        if isinstance(hit, search_layer.BinaryHit):
            rows.append(
                ResultRow(
                    name=hit.name,
                    kind='binary',
                    meta=f'in {hit.package_name}/{hit.version}',
                    blurb=f'provided by {hit.package_name}',
                    selected=hit.package_slug == state.package_slug,
                    link=_select_package_link(state, hit.package_slug, version=hit.version),
                )
            )
        elif isinstance(hit, search_layer.LibraryHit):
            rows.append(
                ResultRow(
                    name=hit.name,
                    kind='library',
                    meta=f'in {hit.package_name}/{hit.version}',
                    blurb=f'{LibraryEcosystem(hit.ecosystem).label} {hit.library_version}',
                    selected=hit.package_slug == state.package_slug,
                    link=_select_package_link(
                        state, hit.package_slug, version=hit.version, tab=TAB_LIBRARIES
                    ),
                )
            )
        else:
            rows.append(
                ResultRow(
                    name=hit.name,
                    kind=hit.source,
                    meta=f'{hit.version_count} version{"" if hit.version_count == 1 else "s"}',
                    blurb=hit.blurb,
                    selected=hit.slug == state.package_slug,
                    link=_select_package_link(state, hit.slug),
                )
            )
    return tuple(rows)


def _collapse_key(hit: search_layer.SearchHit) -> tuple[str, ...] | None:
    """What a hit is collapsed on, or `None` for a kind that never is.

    A package hit already describes every version at once, so only the
    per-version kinds have anything to merge.
    """
    if isinstance(hit, search_layer.BinaryHit):
        return ('binary', hit.package_slug, hit.name)
    if isinstance(hit, search_layer.LibraryHit):
        return ('library', hit.package_slug, hit.ecosystem, hit.name)
    return None


def _collapse_version_duplicates(
    hits: tuple[search_layer.SearchHit, ...],
) -> list[search_layer.SearchHit]:
    """One row per thing, naming the newest version providing it.

    `search()` returns a hit per `Binary` and per `Library` row, and both
    exist per version — correct for a query layer, wrong for this list: one
    binary installed in four versions would spend four of the design's
    fourteen slots saying the same thing. Libraries make that far worse than
    binaries ever did: `pip` is installed in all nineteen pythons on the real
    cluster, so uncollapsed it would fill the list on its own.

    Collapsing keeps each thing at the rank position of its best-ranked hit,
    so the merged ordering is untouched, and reports the newest version
    because that is the one the user is most likely to load. Things of the
    same name from *different* packages stay separate — those are genuinely
    different answers — and so do an R library and a Python distribution
    sharing a name, which are different software entirely.
    """
    ordered: list[search_layer.SearchHit | None] = []
    best: dict[tuple[str, ...], tuple[int, search_layer.SearchHit]] = {}
    for hit in hits:
        key = _collapse_key(hit)
        if key is None:
            ordered.append(hit)
            continue
        seen = best.get(key)
        if seen is None:
            best[key] = (len(ordered), hit)
            ordered.append(None)
        elif version_sort_key(hit.version) > version_sort_key(seen[1].version):  # type: ignore[union-attr]
            best[key] = (seen[0], hit)
    for position, collapsed_hit in best.values():
        ordered[position] = collapsed_hit
    return [hit for hit in ordered if hit is not None]


# --------------------------------------------------------------------------
# detail pane
# --------------------------------------------------------------------------


def _detail_pane(state: CatalogState) -> DetailPane | None:
    """The detail header and tab bar, or `None` when nothing is indexed."""
    package = _resolve_package(state.package_slug)
    version = _resolve_version(package, state.version)
    if package is None or version is None:
        return None

    versions = list(package.versions.all())
    manpage_count = ManPage.objects.filter(version=version).count()
    binaries = list(version.binaries.all())
    library_count = version.libraries.count()

    return DetailPane(
        breadcrumb=f'{package.domain.name} / {package.name} / {version.version}',
        package_name=package.name,
        source_label=package.source,
        blurb=package.blurb,
        versions=tuple(
            VersionPill(
                label=installed.version,
                active=installed.version == version.version,
                link=_detail_link(state, version=installed.version, man=''),
            )
            for installed in versions
        ),
        version_note='· newest first' if len(versions) > 1 else '· only version installed',
        load_line=_load_line(package, version, binaries),
        tabs=tuple(
            TabLink(
                key=key,
                label=_tab_label(key, label, manpage_count, len(binaries), library_count),
                active=state.tab == key,
                link=_detail_link(state, tab=key),
            )
            for key, label in TABS
        ),
        version_id=version.pk,
        version_label=version.version,
        tab=state.tab,
        man=state.man,
        # `binaries` is handed over already fetched: the load line above
        # needs the same list, and the binaries panel would otherwise pay for
        # it a second time on every detail render. The man link builder goes
        # with it so URL construction stays in this module — see
        # `detail_panels.ManLinkBuilder`.
        panel=detail_panels.build_panel(
            package=package,
            version=version,
            binaries=binaries,
            tab=state.tab,
            selected_man=state.man,
            man_link=lambda name: _detail_link(state, man=name),
        ),
    )


def _tab_label(
    key: str, label: str, manpage_count: int, binary_count: int, library_count: int
) -> str:
    if key == TAB_MAN:
        return f'{label} ({manpage_count})'
    if key == 'bin':
        return f'{label} ({binary_count})'
    if key == TAB_LIBRARIES:
        return f'{label} ({library_count})'
    return label


def _load_line(package: Package, version: Version, binaries: list[Binary]) -> str:
    """The exact line to paste into a shell, per the design's two source kinds."""
    if package.source == SoftwareKind.MODULE:
        return f'module load {package.name}/{version.version}'
    primary_binary = binaries[0].name if binaries else package.name
    return f'singularity exec {version.image_path} {primary_binary}'
