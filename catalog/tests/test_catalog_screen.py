"""Tests for the catalog screen — screen 1 of the handoff design.

The screen's central idea is that **the left pane has two modes** (domain
accordion when the query is empty, result list when it is not) and that
flipping between them changes nothing else on the page. Several tests here
exist specifically to pin that down structurally rather than by observation:
`test_should_never_render_the_detail_pane_in_the_results_fragment_*` asserts
the results endpoint's response cannot contain the detail pane at all, and
`test_should_render_an_identical_left_pane_from_the_full_page_and_the_fragment_*`
asserts both entry points render it through the same partial.

Everything here needs a real Postgres: the search mode goes through
`software.search`, which reads trigger-maintained `SearchVectorField`
columns (see the 0004 migration).
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

import pytest
from django.contrib.auth.models import AnonymousUser, Group, User
from django.core.cache import cache
from django.core.management import call_command
from django.test import Client, RequestFactory
from django.urls import reverse
from django.utils import timezone

from ilifu_catalog.accounts.permissions import ADMIN_GROUP_NAME
from ilifu_catalog.software import categories, views_catalog
from ilifu_catalog.software.models import (
    Binary,
    BinaryDiscoveryMethod,
    CategoryRule,
    CategoryRuleType,
    Domain,
    Library,
    LibraryEcosystem,
    ManPage,
    ManPageDiscoveryMethod,
    Package,
    ScanRoot,
    SoftwareKind,
    Version,
)

pytestmark = pytest.mark.django_db

CATALOG_URL = '/'
RESULTS_URL = '/results'
DETAIL_URL = '/detail'
CATEGORISE_URL = '/categorise'
LEFT_BODY_END_MARKER = '<!--/catalog-left-body-->'


# --------------------------------------------------------------------------
# fixtures and builders
# --------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _clear_cache() -> Iterator[None]:
    """Every test starts and ends with a cold cache, in either direction.

    The header stats are cached (see `_index_stats`), and the suite runs
    against a real Redis that outlives any one test — without this, a count
    warmed by one test's page render would leak into another test's header
    assertion, making the module order-dependent.
    """
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def user() -> User:
    return User.objects.create_user(username='n.mokoena', password='irrelevant')


@pytest.fixture
def client(user: User) -> Client:
    """A client already signed in — every route on this screen is login-gated."""
    signed_in = Client()
    signed_in.force_login(user)
    return signed_in


def _domain(slug: str) -> Domain:
    return Domain.objects.get(slug=slug)


def _scan_root(kind: str = SoftwareKind.MODULE) -> ScanRoot:
    path = '/software/modules' if kind == SoftwareKind.MODULE else '/software/containers'
    return ScanRoot.objects.get_or_create(path=path, kind=kind)[0]


def make_package(
    *,
    name: str,
    domain_slug: str = 'radio-astronomy',
    source: str = SoftwareKind.MODULE,
    blurb: str = '',
    versions: tuple[str, ...] = ('1.0',),
    binaries: tuple[str, ...] = (),
    manpages: tuple[str, ...] = (),
    libraries: tuple[str, ...] = (),
) -> Package:
    """Create a package with versions; binaries, man pages and libraries go on every version."""
    package = Package.objects.create(
        slug=name,
        name=name,
        domain=_domain(domain_slug),
        source=source,
        blurb=blurb,
    )
    is_module = source == SoftwareKind.MODULE
    scan_root = _scan_root(source)
    for version_string in versions:
        version = Version.objects.create(
            package=package,
            scan_root=scan_root,
            version=version_string,
            prefix=f'/software/{name}/{version_string}' if is_module else '',
            modulefile=f'/modules/{name}/{version_string}.lua' if is_module else '',
            image_path=('' if is_module else f'/containers/{name}-{version_string}.sif'),
            image_digest='' if is_module else 'sha256:abcd',
            record_type=source,
            binaries_discovered_via=(
                BinaryDiscoveryMethod.MODULE_PATH_WALK
                if is_module
                else BinaryDiscoveryMethod.CONTAINER_PATH_WALK
            ),
            manpages_discovered_via=(
                ManPageDiscoveryMethod.MODULE_MANPATH_WALK
                if is_module
                else ManPageDiscoveryMethod.CONTAINER_MANPATH_WALK
            ),
            last_scanned=timezone.now(),
        )
        for binary_name in binaries:
            Binary.objects.create(
                version=version,
                name=binary_name,
                path=f'/software/{name}/{version_string}/bin/{binary_name}',
                has_man=binary_name in manpages,
            )
        for library_name in libraries:
            Library.objects.create(
                version=version,
                ecosystem=LibraryEcosystem.PYTHON,
                name=library_name,
                library_version='2.1.0',
            )
        for manpage_name in manpages:
            ManPage.objects.create(
                version=version,
                name=manpage_name,
                section=1,
                roff_source='.TH X 1',
                rendered_html='<h1>X</h1>',
            )
    return package


def left_pane_of(body: str) -> str:
    """Slice the `#catalog-left-body` element out of a rendered response.

    Anchored on the closing marker comment `_left_body.html` emits, because
    the element sits in a different position in the full page (after the
    search block) than in the fragment (first in the response).
    """
    start = body.index('<div id="catalog-left-body"')
    end = body.index(LEFT_BODY_END_MARKER, start) + len(LEFT_BODY_END_MARKER)
    return body[start:end]


def tag_with(body: str, tag: str, attribute: str, value: str) -> str:
    """The opening `<tag …>` carrying `attribute="value"`, whitespace-insensitive."""
    match = re.search(rf'<{tag}[^>]*{attribute}="{re.escape(value)}"[^>]*>', body)
    assert match is not None, f'no <{tag}> with {attribute}="{value}"'
    return match.group(0)


def chip_tag(body: str, key: str) -> str:
    return tag_with(body, 'a', 'data-chip', key)


def pushed_state(response: object) -> dict[str, list[str]]:
    """Parse the `HX-Push-Url` header a fragment response carries into a query dict."""
    push_url = response['HX-Push-Url']  # type: ignore[index]
    return parse_qs(urlparse(push_url).query)


# --------------------------------------------------------------------------
# route and access
# --------------------------------------------------------------------------


def test_should_render_the_catalog_when_the_request_is_authenticated(client: Client) -> None:
    make_package(name='casa')

    response = client.get(CATALOG_URL)

    assert response.status_code == 200
    assert 'software/catalog.html' in {t.name for t in response.templates if t.name}


def test_should_not_render_the_catalog_when_the_request_is_anonymous() -> None:
    make_package(name='casa')

    response = Client().get(CATALOG_URL)

    assert 'software/catalog.html' not in {t.name for t in response.templates if t.name}


def test_should_expose_catalog_list_for_the_shared_software_route_to_delegate_to() -> None:
    """`/software` is dispatched by the M2 public list, which resolves this name.

    `views_public.software_route` looks up
    `views_catalog.catalog_list` by attribute name rather than importing it,
    so nothing else in the test suite would notice a rename here — this is
    the assertion that keeps the two milestones' seam honest.
    """
    from ilifu_catalog.software.views_public import software_route

    assert callable(views_catalog.catalog_list)
    assert callable(software_route)


def test_should_gate_the_catalog_on_login_when_it_is_called_directly() -> None:
    """The gate belongs to the screen, not to whoever dispatches to it."""
    request = RequestFactory().get(CATALOG_URL)
    request.user = AnonymousUser()

    response = views_catalog.catalog_list(request)

    assert response.status_code == 302


@pytest.mark.parametrize('url', [RESULTS_URL, DETAIL_URL])
def test_should_redirect_a_fragment_to_login_when_the_request_is_anonymous(url: str) -> None:
    response = Client().get(url)

    assert response.status_code == 302


# --------------------------------------------------------------------------
# the two modes
# --------------------------------------------------------------------------


def test_should_render_the_domain_accordion_when_the_query_is_empty(client: Client) -> None:
    make_package(name='casa')

    body = client.get(CATALOG_URL).content.decode()

    assert 'data-mode="browse"' in body
    assert 'BROWSE BY DOMAIN' in body
    assert 'data-domain="radio-astronomy"' in body


def test_should_render_the_result_list_when_the_query_is_not_empty(client: Client) -> None:
    make_package(name='casa', blurb='Radio astronomy data reduction')

    body = client.get(CATALOG_URL, {'q': 'casa'}).content.decode()

    assert 'data-mode="search"' in body
    assert 'BROWSE BY DOMAIN' not in body
    assert '1 result for &quot;casa&quot;' in body


@pytest.mark.parametrize('query', ['', 'casa'])
def test_should_never_render_the_detail_pane_in_the_results_fragment_when_the_mode_flips(
    client: Client, query: str
) -> None:
    make_package(name='casa')

    body = client.get(RESULTS_URL, {'q': query, 'pkg': 'casa'}).content.decode()

    assert 'id="catalog-detail"' not in body
    assert 'id="catalog-left-body"' in body


def test_should_keep_the_selected_package_in_the_pushed_url_when_the_mode_flips(
    client: Client,
) -> None:
    make_package(name='casa', versions=('6.6.4', '6.5.0'))
    make_package(name='wsclean')

    browse = client.get(RESULTS_URL, {'q': '', 'pkg': 'casa', 'version': '6.5.0'})
    searching = client.get(RESULTS_URL, {'q': 'wsclean', 'pkg': 'casa', 'version': '6.5.0'})

    assert pushed_state(browse)['pkg'] == ['casa']
    assert pushed_state(searching)['pkg'] == ['casa']
    assert pushed_state(searching)['version'] == ['6.5.0']


def test_should_render_an_identical_left_pane_from_the_full_page_and_the_fragment(
    client: Client,
) -> None:
    make_package(name='casa', blurb='Radio astronomy data reduction')
    state = {'q': 'casa', 'pkg': 'casa'}

    page = client.get(CATALOG_URL, state).content.decode()
    fragment = client.get(RESULTS_URL, state).content.decode()

    assert left_pane_of(fragment) == left_pane_of(page)


# --------------------------------------------------------------------------
# browse mode — accordion, scope strip
# --------------------------------------------------------------------------


def test_should_open_only_the_named_domain_when_a_domain_is_open(client: Client) -> None:
    make_package(name='casa', domain_slug='radio-astronomy')
    make_package(name='blast', domain_slug='bioinformatics')

    body = client.get(CATALOG_URL, {'domain': 'bioinformatics'}).content.decode()

    assert body.count('data-domain-open="true"') == 1
    assert 'data-domain-open="true"' in tag_with(body, 'a', 'data-domain', 'bioinformatics')


def test_should_link_an_open_domain_to_a_closed_state_when_it_is_already_open(
    client: Client,
) -> None:
    make_package(name='blast', domain_slug='bioinformatics')

    body = client.get(CATALOG_URL, {'domain': 'bioinformatics'}).content.decode()

    assert 'domain=bioinformatics' not in tag_with(body, 'a', 'data-domain', 'bioinformatics')


def test_should_list_the_packages_of_the_open_domain_when_a_domain_is_open(
    client: Client,
) -> None:
    make_package(name='blast', domain_slug='bioinformatics', versions=('2.15.0', '2.14.0'))

    body = client.get(CATALOG_URL, {'domain': 'bioinformatics'}).content.decode()

    assert 'data-package="blast"' in body
    assert '>mod<' in body
    assert '>2v<' in body


def test_should_tag_a_container_package_as_sif_when_the_domain_is_open(client: Client) -> None:
    make_package(name='sofia', domain_slug='radio-astronomy', source=SoftwareKind.CONTAINER)

    body = client.get(CATALOG_URL, {'domain': 'radio-astronomy'}).content.decode()

    assert '>sif<' in body


def test_should_cap_the_open_domain_at_the_preview_limit_when_it_has_more_packages(
    client: Client,
) -> None:
    for index in range(views_catalog.DOMAIN_PREVIEW_LIMIT + 3):
        make_package(name=f'pkg{index:02d}', domain_slug='bioinformatics')

    body = client.get(CATALOG_URL, {'domain': 'bioinformatics'}).content.decode()

    assert body.count('data-package=') == views_catalog.DOMAIN_PREVIEW_LIMIT
    assert f'show all {views_catalog.DOMAIN_PREVIEW_LIMIT + 3} →' in body


def test_should_list_every_package_of_the_domain_when_show_all_is_requested(
    client: Client,
) -> None:
    for index in range(views_catalog.DOMAIN_PREVIEW_LIMIT + 3):
        make_package(name=f'pkg{index:02d}', domain_slug='bioinformatics')

    body = client.get(CATALOG_URL, {'domain': 'bioinformatics', 'domain_all': '1'}).content.decode()

    assert body.count('data-package=') == views_catalog.DOMAIN_PREVIEW_LIMIT + 3


def test_should_hide_show_all_when_the_open_domain_fits_inside_the_preview(
    client: Client,
) -> None:
    """A `show all 3 →` under three visible rows is a link that does nothing."""
    for index in range(3):
        make_package(name=f'pkg{index}', domain_slug='bioinformatics')

    body = client.get(CATALOG_URL, {'domain': 'bioinformatics'}).content.decode()

    assert 'show all' not in body


def test_should_hide_show_all_when_every_package_is_already_listed(client: Client) -> None:
    for index in range(views_catalog.DOMAIN_PREVIEW_LIMIT + 3):
        make_package(name=f'pkg{index:02d}', domain_slug='bioinformatics')

    body = client.get(CATALOG_URL, {'domain': 'bioinformatics', 'domain_all': '1'}).content.decode()

    assert 'show all' not in body


def test_should_render_the_scope_strip_when_a_domain_is_open_and_the_query_is_empty(
    client: Client,
) -> None:
    make_package(name='blast', domain_slug='bioinformatics')

    body = client.get(CATALOG_URL, {'domain': 'bioinformatics'}).content.decode()

    assert 'browsing Bioinformatics' in body


def test_should_hide_the_scope_strip_when_no_domain_is_open(client: Client) -> None:
    make_package(name='blast', domain_slug='bioinformatics')

    body = client.get(CATALOG_URL).content.decode()

    assert 'browsing ' not in body


def test_should_ignore_an_unknown_domain_when_it_is_named_in_the_url(client: Client) -> None:
    make_package(name='blast', domain_slug='bioinformatics')

    response = client.get(RESULTS_URL, {'domain': 'not-a-domain'})

    assert 'domain' not in pushed_state(response)
    assert 'data-domain-open="true"' not in response.content.decode()


# --------------------------------------------------------------------------
# filter chips
# --------------------------------------------------------------------------


def test_should_mark_the_module_chip_active_when_the_source_filter_is_module(
    client: Client,
) -> None:
    make_package(name='casa')

    body = client.get(CATALOG_URL, {'src': 'module'}).content.decode()

    assert 'catalog-chip--is-active' in chip_tag(body, 'module')
    assert 'catalog-chip--is-active' not in chip_tag(body, 'all')


def test_should_mark_all_sources_active_when_the_source_filter_is_unrecognised(
    client: Client,
) -> None:
    make_package(name='casa')

    body = client.get(CATALOG_URL, {'src': 'nonsense'}).content.decode()

    assert 'catalog-chip--is-active' in chip_tag(body, 'all')


def test_should_restrict_the_domain_accordion_to_modules_when_the_source_filter_is_module(
    client: Client,
) -> None:
    make_package(name='casa', domain_slug='radio-astronomy')
    make_package(name='sofia', domain_slug='radio-astronomy', source=SoftwareKind.CONTAINER)

    body = client.get(CATALOG_URL, {'domain': 'radio-astronomy', 'src': 'module'}).content.decode()

    assert 'data-package="casa"' in body
    assert 'data-package="sofia"' not in body


def test_should_restrict_the_domain_accordion_to_documented_packages_when_has_man_is_set(
    client: Client,
) -> None:
    make_package(name='casa', domain_slug='radio-astronomy', manpages=('casa',))
    make_package(name='wsclean', domain_slug='radio-astronomy')

    body = client.get(CATALOG_URL, {'domain': 'radio-astronomy', 'has_man': '1'}).content.decode()

    assert 'data-package="casa"' in body
    assert 'data-package="wsclean"' not in body


def test_should_report_every_installed_version_when_has_man_is_set(client: Client) -> None:
    """`4v` is how many versions are installed, not how many carry a man page.

    The design reads it straight off `x.versions.length`, with no filter
    applied. A `has_man` join on the same queryset silently rewrites the
    number, which turns a filter into a wrong inventory claim.
    """
    package = make_package(
        name='casa', domain_slug='radio-astronomy', versions=('1.0', '2.0', '3.0')
    )
    ManPage.objects.create(
        version=package.versions.first(),
        name='casa',
        section=1,
        roff_source='.TH CASA 1',
        rendered_html='<h1>CASA</h1>',
    )

    body = client.get(CATALOG_URL, {'domain': 'radio-astronomy', 'has_man': '1'}).content.decode()

    assert '<span class="catalog-row__meta">3v</span>' in body


def test_should_run_no_facet_count_queries_on_a_results_fragment(
    client: Client, django_assert_max_num_queries: object
) -> None:
    """The left pane draws no facet counts, so the fragment must not compute any.

    `search()` computes them by default; this screen opts out. Bounded here
    rather than pinned exactly, because the point is that the number does not
    grow with the catalogue.
    """
    for index in range(20):
        make_package(name=f'pkg{index:02d}', versions=('1.0', '2.0'), binaries=(f'bin{index:02d}',))

    with django_assert_max_num_queries(8) as captured:  # type: ignore[operator]
        client.get(RESULTS_URL, {'q': 'pkg'})

    assert [q['sql'] for q in captured.captured_queries if 'COUNT(*)' in q['sql'].upper()] == []


def test_should_toggle_has_man_off_again_when_it_is_already_set(client: Client) -> None:
    make_package(name='casa')

    body = client.get(CATALOG_URL, {'has_man': '1'}).content.decode()

    assert 'has_man=1' not in chip_tag(body, 'has_man')


def test_should_restrict_search_to_containers_when_the_source_filter_is_container(
    client: Client,
) -> None:
    make_package(name='casa', source=SoftwareKind.MODULE)
    make_package(name='casacore', source=SoftwareKind.CONTAINER)

    body = client.get(CATALOG_URL, {'q': 'casa', 'src': 'container'}).content.decode()

    assert 'data-result="casacore"' in body
    assert 'data-result="casa"' not in body


# --------------------------------------------------------------------------
# search mode — rows, binary hits, empty state
# --------------------------------------------------------------------------


def test_should_render_a_package_hit_with_its_version_count_when_a_package_matches(
    client: Client,
) -> None:
    make_package(name='casa', blurb='Radio astronomy data reduction', versions=('6.6.4', '6.5.0'))

    body = client.get(CATALOG_URL, {'q': 'casa'}).content.decode()

    assert 'data-result="casa"' in body
    assert 'data-result-kind="module"' in body
    assert '2 versions' in body
    assert 'Radio astronomy data reduction' in body


def test_should_render_one_version_singular_when_a_package_hit_has_a_single_version(
    client: Client,
) -> None:
    make_package(name='casa', versions=('6.6.4',))

    body = client.get(CATALOG_URL, {'q': 'casa'}).content.decode()

    assert '1 version<' in body


def test_should_render_a_binary_hit_as_a_first_class_row_when_a_binary_matches(
    client: Client,
) -> None:
    make_package(name='blast', versions=('2.15.0',), binaries=('blastn',))

    body = client.get(CATALOG_URL, {'q': 'blastn'}).content.decode()

    assert 'data-result="blastn"' in body
    assert 'data-result-kind="binary"' in body
    assert 'in blast/2.15.0' in body
    assert 'provided by blast' in body


def test_should_open_the_providing_package_and_version_when_a_binary_hit_is_selected(
    client: Client,
) -> None:
    make_package(name='blast', versions=('2.15.0',), binaries=('blastn',))

    body = client.get(CATALOG_URL, {'q': 'blastn'}).content.decode()
    row = tag_with(body, 'a', 'data-result', 'blastn')

    assert 'pkg=blast' in row
    assert 'version=2.15.0' in row


def test_should_collapse_one_binary_to_one_row_when_several_versions_provide_it(
    client: Client,
) -> None:
    """`search()` yields a hit per `Binary` row, i.e. one per version.

    Left unfiltered, a binary installed in four versions would take four of
    the fourteen result slots to say the same thing four times.
    """
    make_package(name='blast', versions=('2.15.0', '2.14.1', '2.13.0'), binaries=('blastn',))

    body = client.get(CATALOG_URL, {'q': 'blastn'}).content.decode()

    assert body.count('data-result="blastn"') == 1


def test_should_name_the_newest_providing_version_when_a_binary_row_is_collapsed(
    client: Client,
) -> None:
    make_package(name='blast', versions=('2.9.0', '2.15.0', '2.10.0'), binaries=('blastn',))

    body = client.get(CATALOG_URL, {'q': 'blastn'}).content.decode()

    assert 'in blast/2.15.0' in body
    assert 'in blast/2.10.0' not in body


def test_should_render_a_library_hit_as_a_first_class_row_when_a_library_matches(
    client: Client,
) -> None:
    """Nothing in the catalogue is named `numpy`; it lives inside a python.

    A result list that could not say so would answer "no such software" to a
    question whose answer is `module load python/3.13.2`.
    """
    make_package(name='python', versions=('3.13.2',), libraries=('numpy',))

    body = client.get(CATALOG_URL, {'q': 'numpy'}).content.decode()

    assert 'data-result="numpy"' in body
    assert 'data-result-kind="library"' in body
    assert 'in python/3.13.2' in body
    assert 'Python packages 2.1.0' in body


def test_should_open_the_libraries_tab_when_a_library_hit_is_selected(client: Client) -> None:
    """Landing a `numpy` click on `man pages (0)` would hide what was clicked.

    A documented exception to the selection cascade, and the reason the
    libraries tab has to be a tab at all: `tab` is URL state a link can carry,
    a scroll position within another tab is not.
    """
    make_package(name='python', versions=('3.13.2',), libraries=('numpy',))

    body = client.get(CATALOG_URL, {'q': 'numpy'}).content.decode()
    row = tag_with(body, 'a', 'data-result', 'numpy')

    assert 'pkg=python' in row
    assert 'version=3.13.2' in row
    assert 'tab=libs' in row


def test_should_collapse_one_library_to_one_row_when_many_versions_provide_it(
    client: Client,
) -> None:
    """`pip` is installed in all nineteen pythons on the real cluster.

    Uncollapsed that is nineteen of the design's fourteen slots spent saying
    one thing — libraries make this far worse than binaries ever did, where
    the worst real case was a handful of versions.
    """
    versions = tuple(f'3.{minor}.0' for minor in range(6, 20))
    make_package(name='python', versions=versions, libraries=('pip',))

    body = client.get(CATALOG_URL, {'q': 'pip'}).content.decode()

    assert body.count('data-result="pip"') == 1
    assert 'in python/3.19.0' in body


def test_should_keep_same_named_binaries_of_different_packages_apart_when_both_match(
    client: Client,
) -> None:
    make_package(name='python', versions=('3.12.4',), binaries=('python3',))
    make_package(name='pytorch', versions=('2.3.1',), binaries=('python3',))

    body = client.get(CATALOG_URL, {'q': 'python3'}).content.decode()

    assert body.count('data-result-kind="binary"') == 2


def test_should_render_the_empty_state_when_the_query_matches_nothing(client: Client) -> None:
    make_package(name='casa')

    body = client.get(CATALOG_URL, {'q': 'bwa-meth'}).content.decode()

    assert 'No software matching &quot;bwa-meth&quot;' in body
    assert 'request it →' in body


def test_should_prefill_the_request_form_with_the_query_when_the_empty_state_is_rendered(
    client: Client,
) -> None:
    make_package(name='casa')

    body = client.get(CATALOG_URL, {'q': 'bwa meth'}).content.decode()

    assert f'{reverse(views_catalog.REQUEST_FORM_ROUTE)}?name=bwa+meth' in body


def test_should_not_render_the_empty_state_when_the_query_matches(client: Client) -> None:
    make_package(name='casa')

    body = client.get(CATALOG_URL, {'q': 'casa'}).content.decode()

    assert 'request it →' not in body


def test_should_mark_the_result_row_of_the_selected_package_when_it_is_shown(
    client: Client,
) -> None:
    make_package(name='casa')
    make_package(name='casacore')

    body = client.get(CATALOG_URL, {'q': 'casa', 'pkg': 'casacore'}).content.decode()

    assert 'catalog-row--is-selected' in tag_with(body, 'a', 'data-result', 'casacore')


# --------------------------------------------------------------------------
# detail pane header
# --------------------------------------------------------------------------


def test_should_render_the_breadcrumb_when_a_package_is_selected(client: Client) -> None:
    make_package(name='casa', domain_slug='radio-astronomy', versions=('6.6.4',))

    body = client.get(CATALOG_URL, {'pkg': 'casa'}).content.decode()

    assert 'Radio astronomy / casa / 6.6.4' in body


def test_should_order_version_pills_newest_first_when_several_versions_exist(
    client: Client,
) -> None:
    make_package(name='casa', versions=('6.5.0', '6.10.0', '6.6.4'))

    body = client.get(CATALOG_URL, {'pkg': 'casa'}).content.decode()
    pills = re.findall(r'data-version="([^"]+)"', body)

    assert pills == ['6.10.0', '6.6.4', '6.5.0']
    assert '· newest first' in body


def test_should_note_only_version_installed_when_the_package_has_one_version(
    client: Client,
) -> None:
    make_package(name='casa', versions=('6.6.4',))

    body = client.get(CATALOG_URL, {'pkg': 'casa'}).content.decode()

    assert '· only version installed' in body


def test_should_select_the_newest_version_when_the_url_names_none(client: Client) -> None:
    make_package(name='casa', versions=('6.5.0', '6.10.0'))

    response = client.get(DETAIL_URL, {'pkg': 'casa'})

    assert pushed_state(response)['version'] == ['6.10.0']


def test_should_fall_back_to_the_newest_version_when_the_url_names_one_not_installed(
    client: Client,
) -> None:
    make_package(name='casa', versions=('6.5.0', '6.10.0'))

    response = client.get(DETAIL_URL, {'pkg': 'casa', 'version': '99.0'})

    assert pushed_state(response)['version'] == ['6.10.0']


def test_should_render_the_module_load_line_when_the_package_is_a_module(
    client: Client,
) -> None:
    make_package(name='casa', versions=('6.6.4',))

    body = client.get(CATALOG_URL, {'pkg': 'casa'}).content.decode()

    assert 'module load casa/6.6.4' in body


def test_should_render_the_singularity_exec_line_when_the_package_is_a_container(
    client: Client,
) -> None:
    make_package(
        name='sofia',
        source=SoftwareKind.CONTAINER,
        versions=('2.0.1',),
        binaries=('sofia',),
    )

    body = client.get(CATALOG_URL, {'pkg': 'sofia'}).content.decode()

    assert 'singularity exec /containers/sofia-2.0.1.sif sofia' in body


def test_should_name_the_package_in_the_run_line_when_a_container_lists_no_binaries(
    client: Client,
) -> None:
    make_package(name='sofia', source=SoftwareKind.CONTAINER, versions=('2.0.1',))

    body = client.get(CATALOG_URL, {'pkg': 'sofia'}).content.decode()

    assert 'singularity exec /containers/sofia-2.0.1.sif sofia' in body


def test_should_count_man_pages_and_binaries_on_the_tab_bar_when_a_version_is_selected(
    client: Client,
) -> None:
    make_package(
        name='casa',
        versions=('6.6.4',),
        binaries=('casa', 'casaviewer'),
        manpages=('casa',),
    )

    body = client.get(CATALOG_URL, {'pkg': 'casa'}).content.decode()

    assert 'man pages (1)' in body
    assert 'binaries (2)' in body


def test_should_render_the_source_badge_and_blurb_when_a_package_is_selected(
    client: Client,
) -> None:
    make_package(name='casa', blurb='Radio astronomy data reduction')

    body = client.get(CATALOG_URL, {'pkg': 'casa'}).content.decode()

    assert 'Radio astronomy data reduction' in body
    assert 'catalog-detail__badge' in body


def test_should_render_the_empty_detail_pane_when_the_catalogue_has_no_packages(
    client: Client,
) -> None:
    body = client.get(CATALOG_URL).content.decode()

    assert 'id="catalog-detail"' in body
    assert 'Nothing is indexed yet' in body


def test_should_fall_back_to_the_first_package_when_the_url_names_an_unknown_one(
    client: Client,
) -> None:
    make_package(name='blast')
    make_package(name='casa')

    response = client.get(DETAIL_URL, {'pkg': 'not-a-package'})

    assert pushed_state(response)['pkg'] == ['blast']


# --------------------------------------------------------------------------
# tab bar and the M4 seam
# --------------------------------------------------------------------------


def test_should_render_every_tab_when_a_package_is_selected(client: Client) -> None:
    make_package(name='casa')

    body = client.get(CATALOG_URL, {'pkg': 'casa'}).content.decode()

    for tab in ('man', 'bin', 'env', 'prov'):
        assert f'data-tab-link="{tab}"' in body


def test_should_mark_the_named_tab_active_when_it_is_selected(client: Client) -> None:
    make_package(name='casa')

    body = client.get(CATALOG_URL, {'pkg': 'casa', 'tab': 'env'}).content.decode()

    assert 'catalog-tab--is-active' in tag_with(body, 'a', 'data-tab-link', 'env')


def test_should_fall_back_to_the_man_tab_when_the_url_names_an_unknown_tab(
    client: Client,
) -> None:
    make_package(name='casa')

    response = client.get(DETAIL_URL, {'pkg': 'casa', 'tab': 'nonsense'})

    # `man` is the default tab, so the canonical URL omits the key entirely.
    assert 'tab' not in pushed_state(response)
    assert 'catalog-tab--is-active' in tag_with(
        response.content.decode(), 'a', 'data-tab-link', 'man'
    )


def test_should_expose_the_m4_panel_mount_when_the_detail_pane_renders(client: Client) -> None:
    make_package(name='casa', versions=('6.6.4',), manpages=('casa',))

    body = client.get(CATALOG_URL, {'pkg': 'casa', 'tab': 'bin'}).content.decode()

    assert 'id="catalog-tab-panel"' in body
    assert 'data-tab="bin"' in body


# --------------------------------------------------------------------------
# selection cascade
# --------------------------------------------------------------------------


def test_should_reset_version_man_and_tab_when_a_package_row_is_selected(
    client: Client,
) -> None:
    make_package(name='casa', domain_slug='radio-astronomy', versions=('6.6.4',))
    make_package(name='wsclean', domain_slug='radio-astronomy', versions=('3.4',))

    body = client.get(
        CATALOG_URL,
        {'domain': 'radio-astronomy', 'pkg': 'casa', 'version': '6.6.4', 'tab': 'env', 'man': 'x'},
    ).content.decode()
    row = tag_with(body, 'a', 'data-package', 'wsclean')

    assert 'pkg=wsclean' in row
    assert 'version=' not in row
    assert 'man=' not in row
    assert 'tab=env' not in row


def test_should_reset_the_man_page_but_keep_the_tab_when_a_version_pill_is_selected(
    client: Client,
) -> None:
    make_package(name='casa', versions=('6.6.4', '6.5.0'), manpages=('casa',))

    body = client.get(
        CATALOG_URL, {'pkg': 'casa', 'version': '6.6.4', 'tab': 'env', 'man': 'casa'}
    ).content.decode()
    pill = tag_with(body, 'a', 'data-version', '6.5.0')

    assert 'man=' not in pill
    assert 'tab=env' in pill


def test_should_keep_the_man_page_when_a_tab_is_selected(client: Client) -> None:
    make_package(name='casa', versions=('6.6.4',), manpages=('casa', 'casaviewer'))

    body = client.get(CATALOG_URL, {'pkg': 'casa', 'man': 'casaviewer'}).content.decode()

    assert 'man=casaviewer' in tag_with(body, 'a', 'data-tab-link', 'prov')


def test_should_fall_back_to_the_first_man_page_when_the_url_names_one_not_on_this_version(
    client: Client,
) -> None:
    make_package(name='casa', versions=('6.6.4',), manpages=('casa', 'casaviewer'))

    response = client.get(DETAIL_URL, {'pkg': 'casa', 'man': 'nonsense'})

    assert pushed_state(response)['man'] == ['casa']


def test_should_select_no_man_page_when_the_version_has_none(client: Client) -> None:
    make_package(name='casa', versions=('6.6.4',))

    response = client.get(DETAIL_URL, {'pkg': 'casa', 'man': 'casa'})

    assert 'man' not in pushed_state(response)


# --------------------------------------------------------------------------
# URL state
# --------------------------------------------------------------------------


def test_should_push_the_whole_state_when_the_results_fragment_is_requested(
    client: Client,
) -> None:
    make_package(name='casa', versions=('6.6.4',), manpages=('casa',))

    response = client.get(
        RESULTS_URL,
        {
            'q': 'casa',
            'src': 'module',
            'has_man': '1',
            'domain': 'radio-astronomy',
            'pkg': 'casa',
            'version': '6.6.4',
            'tab': 'env',
            'man': 'casa',
        },
    )

    assert pushed_state(response) == {
        'q': ['casa'],
        'src': ['module'],
        'has_man': ['1'],
        'domain': ['radio-astronomy'],
        'pkg': ['casa'],
        'version': ['6.6.4'],
        'tab': ['env'],
        'man': ['casa'],
    }
    assert urlparse(response['HX-Push-Url']).path == CATALOG_URL


def test_should_push_the_whole_state_when_the_detail_fragment_is_requested(
    client: Client,
) -> None:
    make_package(name='casa', versions=('6.6.4',))

    response = client.get(DETAIL_URL, {'pkg': 'casa', 'tab': 'bin'})

    assert pushed_state(response)['tab'] == ['bin']
    assert urlparse(response['HX-Push-Url']).path == CATALOG_URL


def test_should_restore_the_same_state_when_a_pushed_url_is_pasted(client: Client) -> None:
    make_package(
        name='casa',
        domain_slug='radio-astronomy',
        versions=('6.6.4', '6.5.0'),
        manpages=('casa', 'casaviewer'),
    )
    fragment = client.get(
        DETAIL_URL, {'pkg': 'casa', 'version': '6.5.0', 'tab': 'env', 'man': 'casaviewer'}
    )

    pasted = client.get(fragment['HX-Push-Url']).content.decode()

    assert 'Radio astronomy / casa / 6.5.0' in pasted
    assert 'module load casa/6.5.0' in pasted
    assert 'catalog-tab--is-active' in tag_with(pasted, 'a', 'data-tab-link', 'env')
    assert 'data-selected-man="casaviewer"' in pasted


def test_should_omit_defaulted_keys_from_the_pushed_url_when_nothing_is_selected(
    client: Client,
) -> None:
    make_package(name='casa', versions=('6.6.4',))

    response = client.get(RESULTS_URL)

    assert 'q' not in pushed_state(response)
    assert 'src' not in pushed_state(response)
    assert 'has_man' not in pushed_state(response)


# --------------------------------------------------------------------------
# fragment composition
# --------------------------------------------------------------------------


def test_should_swap_the_left_pane_out_of_band_when_the_detail_fragment_is_requested(
    client: Client,
) -> None:
    make_package(name='casa')

    body = client.get(DETAIL_URL, {'pkg': 'casa'}).content.decode()

    assert 'id="catalog-detail"' in body
    assert 'id="catalog-left-body"' in body
    assert 'hx-swap-oob="true"' in body


@pytest.mark.parametrize('url', [RESULTS_URL, DETAIL_URL])
def test_should_refresh_the_hidden_url_state_when_a_fragment_is_requested(
    client: Client, url: str
) -> None:
    make_package(name='casa')

    body = client.get(url, {'pkg': 'casa', 'src': 'module'}).content.decode()

    assert 'id="catalog-form-state"' in body
    assert re.search(r'name="src"\s+value="module"', body) is not None


def test_should_leak_no_template_syntax_into_the_page_when_the_screen_renders(
    client: Client,
) -> None:
    """A multi-line `{# … #}` is emitted verbatim by Django, not stripped.

    Django's lexer matches `{#` comments with a regex carrying no DOTALL
    flag, so one spanning two lines is never recognised as a comment — it
    reaches the browser as text and (being in `<head>`) gets hoisted to the
    top of the visible page. base.html had two, so every screen in the app
    rendered a paragraph of implementation notes above its header. This
    catches a reintroduction anywhere in this screen's template chain.
    """
    make_package(name='casa')

    body = client.get(CATALOG_URL).content.decode()

    assert '{#' not in body
    assert '{% ' not in body


def test_should_define_an_on_code_colour_for_every_theme_in_the_token_sheet() -> None:
    """The load line draws its text on `--code`, which needs an on-surface pair.

    `idia` sets `--code` and `--fg` to the same navy, so a load line coloured
    `--fg` is invisible there, and no other shipped token is light in every
    theme. `--on-code` is that pair; this asserts no theme loses it.
    """
    from pathlib import Path

    import ilifu_catalog
    from ilifu_catalog.theming import VALID_THEMES

    tokens = (Path(ilifu_catalog.__file__).parent / 'static' / 'css' / 'tokens.css').read_text()

    assert tokens.count('--on-code:') == len(VALID_THEMES)


def test_should_link_the_docs_site_in_the_header_when_signed_in(client: Client) -> None:
    """The docs link is `DOCS_URL` (settings-configurable), not a dead anchor."""
    body = client.get('/').content.decode()

    assert 'https://docs.ilifu.ac.za' in body
    assert '#docs' not in body


def test_should_render_the_header_stats_from_the_index_when_the_screen_loads(
    client: Client,
) -> None:
    make_package(name='casa', versions=('6.6.4',), binaries=('casa', 'casaviewer'))

    body = client.get(CATALOG_URL).content.decode()

    assert '1 package · 2 binaries' in body


def test_should_report_when_nothing_has_been_scanned_yet_in_the_header_stats(
    client: Client,
) -> None:
    body = client.get(CATALOG_URL).content.decode()

    assert 'never scanned' in body


def test_should_serve_the_header_stats_from_cache_within_the_ttl(
    django_assert_num_queries: Any,
) -> None:
    # The stats line reads four unbounded counts plus an aggregate; on every
    # authed page render of three screens that is a per-request full-table
    # scan tax. Within the TTL the second call must not touch the database.
    make_package(name='casa', versions=('6.6.4',), binaries=('casa',))
    first = views_catalog._index_stats()

    with django_assert_num_queries(0):
        second = views_catalog._index_stats()

    assert second == first


class _BrokenCache:
    """A cache whose backend is unreachable, as django.core.cache sees it."""

    def get_or_set(self, *args: Any, **kwargs: Any) -> None:
        raise ConnectionError('redis is away')


def test_should_fall_back_to_live_stats_when_the_cache_is_unreachable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Before the stats line was cached, the only Redis touch on an authed
    # render was the session read, which Django deliberately lets fail soft
    # (`cached_db` swallows cache errors). The cache here is an optimisation,
    # never a dependency: a Redis outage must cost the counts' round-trip,
    # not the page.
    make_package(name='casa', versions=('6.6.4',), binaries=('casa',))
    monkeypatch.setattr(views_catalog, 'cache', _BrokenCache())

    assert '1 package · 1 binary' in views_catalog._index_stats()


def test_should_cap_the_header_stats_staleness_at_a_minute(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # "60 s of staleness is invisible" is the whole justification for the
    # cache having no invalidation hook in ingest; this pins the entry's
    # lifetime so the TTL cannot silently grow past what that argument covers.
    recorded: dict[str, Any] = {}

    class _RecordingCache:
        def get_or_set(self, key: str, default: Any, timeout: Any = None) -> Any:
            recorded['timeout'] = timeout
            return default()

    monkeypatch.setattr(views_catalog, 'cache', _RecordingCache())
    views_catalog._index_stats()

    assert recorded['timeout'] == 60


def test_should_recompute_the_header_stats_when_the_cache_is_empty(
    client: Client,
) -> None:
    # Guards against caching forever: once the entry is gone, a changed
    # package count must show up rather than the stale line being re-served.
    assert '0 packages' in client.get(CATALOG_URL).content.decode()

    make_package(name='casa', versions=('6.6.4',), binaries=('casa',))
    cache.delete(views_catalog.INDEX_COUNTS_CACHE_KEY)

    assert '1 package · 1 binary' in client.get(CATALOG_URL).content.decode()


def test_should_compute_the_index_counts_with_five_queries_when_cold(
    django_assert_num_queries: Any,
) -> None:
    # The steady-state screen budgets assert what the cache saves; this pins
    # what the once-a-minute cold render pays, so a query added to the
    # compute path fails a test instead of hiding behind a warm cache.
    with django_assert_num_queries(5):
        views_catalog._compute_index_counts()


# --------------------------------------------------------------------------
# The detail pane's admin-only `categorise as` control (`/categorise`).
#
# The admin gate itself is covered by `test_admin_screen.ADMIN_ROUTES`, which
# lists this route deliberately: those three properties belong to
# `admin_required`, not to a screen. What is left here is behaviour.
#
# The mechanism under test is that applying a category writes BOTH a
# per-package `CategoryRule` and the package's own domain. Only the rule makes
# the change durable — `recategorise` recomputes every domain from the rule
# table — so `test_should_keep_the_new_domain_when_the_rules_are_re_applied_to_
# every_package` is the test that would fail if this were ever simplified into
# a bare `Package.domain` write.
# --------------------------------------------------------------------------

ADMIN_HTMX = {'HTTP_HX_REQUEST': 'true'}


@pytest.fixture
def admin_user() -> User:
    signed_in_user = User.objects.create_user(username='s.staff', password='irrelevant')
    signed_in_user.groups.add(Group.objects.get_or_create(name=ADMIN_GROUP_NAME)[0])
    return signed_in_user


@pytest.fixture
def admin_client(admin_user: User) -> Client:
    """A client signed in as a member of `ilifu-software-admin`."""
    signed_in = Client()
    signed_in.force_login(admin_user)
    return signed_in


def categorise(
    client: Client, *, pkg: str, domain_slug: str, htmx: bool = True, **params: str
) -> object:
    """POST the categorise control the way the rendered form does.

    State except `q` rides in the query string; `q` and the chosen domain
    arrive in the body, because `hx-include` on a POST encodes into the body.

    The body key comes from `_KEY_CATEGORISE_DOMAIN` rather than a literal, so
    that renaming it to `domain` genuinely reproduces the collision
    `test_should_keep_the_open_domain_when_a_category_is_applied` guards. With
    the name hardcoded here that test passed either way.
    """
    query = urlencode({'pkg': pkg, **params})
    return client.post(
        f'{CATEGORISE_URL}?{query}',
        {views_catalog._KEY_CATEGORISE_DOMAIN: domain_slug},
        **(ADMIN_HTMX if htmx else {}),
    )


def domain_count_in(left_pane: str, slug: str) -> str:
    """The accordion row count `_left_browse.html` renders for one domain."""
    row = left_pane.index(f'data-domain="{slug}"')
    match = re.search(r'catalog-domain__count">(\d+)<', left_pane[row:])
    assert match is not None, f'no count for domain {slug!r}'
    return match.group(1)


def override_rules() -> list[CategoryRule]:
    return list(
        CategoryRule.objects.filter(priority=categories.OVERRIDE_RULE_PRIORITY).select_related(
            'domain'
        )
    )


# ---- the control in the pane -------------------------------------------


def test_should_render_the_categorise_control_when_the_user_is_an_admin(
    admin_client: Client,
) -> None:
    make_package(name='bamtools', domain_slug='uncategorised')

    body = admin_client.get(CATALOG_URL, {'pkg': 'bamtools'}).content.decode()

    assert 'data-categorise' in body


def test_should_not_leak_a_template_comment_into_the_pane_when_the_control_renders(
    admin_client: Client,
) -> None:
    """Django's `{# #}` is single-line only — a multi-line one renders as text.

    It shipped that way once, and every assertion above still passed: the form
    was there, the comment was simply printed above it. Cheap to pin, and it
    catches the same mistake in any comment added to this partial later.
    """
    make_package(name='bamtools', domain_slug='uncategorised')

    body = admin_client.get(CATALOG_URL, {'pkg': 'bamtools'}).content.decode()

    assert '{#' not in body
    assert 'catalog_categorise is @admin_required' not in body


def test_should_not_render_the_categorise_control_when_the_user_is_not_an_admin(
    client: Client,
) -> None:
    make_package(name='bamtools', domain_slug='uncategorised')

    body = client.get(CATALOG_URL, {'pkg': 'bamtools'}).content.decode()

    assert 'data-categorise' not in body


def test_should_render_the_categorise_control_when_the_package_is_already_categorised(
    admin_client: Client,
) -> None:
    # Correcting a package the rules got wrong is the same act as triaging one
    # they missed, so the control is not restricted to Uncategorised.
    make_package(name='casa', domain_slug='radio-astronomy')

    body = admin_client.get(CATALOG_URL, {'pkg': 'casa'}).content.decode()

    assert 'data-categorise' in body


def test_should_preselect_the_current_domain_when_the_categorise_control_renders(
    admin_client: Client,
) -> None:
    make_package(name='casa', domain_slug='radio-astronomy')

    body = admin_client.get(CATALOG_URL, {'pkg': 'casa'}).content.decode()

    assert '<option value="radio-astronomy" selected>' in body


def test_should_render_no_categorise_control_when_the_catalogue_has_no_packages(
    admin_client: Client,
) -> None:
    body = admin_client.get(CATALOG_URL).content.decode()

    assert 'data-categorise' not in body


# ---- the write ----------------------------------------------------------


def test_should_set_the_package_domain_when_an_admin_applies_a_category(
    admin_client: Client,
) -> None:
    package = make_package(name='bamtools', domain_slug='uncategorised')

    categorise(admin_client, pkg='bamtools', domain_slug='bioinformatics')

    package.refresh_from_db()
    assert package.domain.slug == 'bioinformatics'


def test_should_write_an_override_rule_when_an_admin_applies_a_category(
    admin_client: Client,
) -> None:
    make_package(name='bamtools', domain_slug='uncategorised')

    categorise(admin_client, pkg='bamtools', domain_slug='bioinformatics')

    rules = override_rules()
    assert [(r.pattern, r.rule_type, r.domain.slug) for r in rules] == [
        ('^bamtools(?: |$)', CategoryRuleType.REGEX, 'bioinformatics')
    ]


def test_should_keep_the_new_domain_when_the_rules_are_re_applied_to_every_package(
    admin_client: Client,
) -> None:
    """The reason this writes a rule and not just `Package.domain`.

    The admin screen's `re-apply rules to every package` recomputes every
    domain from the rule table. A bare domain write would be silently undone
    here; the override rule outranks the seeded `^casa\\b` band instead.
    """
    package = make_package(name='casa', domain_slug='radio-astronomy')
    categorise(admin_client, pkg='casa', domain_slug='bioinformatics')

    call_command('recategorise')

    package.refresh_from_db()
    assert package.domain.slug == 'bioinformatics'


def test_should_not_claim_a_longer_name_sharing_the_prefix_when_the_rules_are_re_applied(
    admin_client: Client,
) -> None:
    # `^python\b` would take `python-ml` too — `-` is a non-word character.
    make_package(name='python', domain_slug='languages-compilers')
    sibling = make_package(name='python-ml', domain_slug='uncategorised')
    categorise(admin_client, pkg='python', domain_slug='radio-astronomy')

    call_command('recategorise')

    sibling.refresh_from_db()
    assert sibling.domain.slug != 'radio-astronomy'


def test_should_update_the_existing_rule_when_the_same_package_is_categorised_twice(
    admin_client: Client,
) -> None:
    make_package(name='bamtools', domain_slug='uncategorised')

    categorise(admin_client, pkg='bamtools', domain_slug='bioinformatics')
    categorise(admin_client, pkg='bamtools', domain_slug='workflow-utilities')

    rules = override_rules()
    assert len(rules) == 1
    assert rules[0].domain.slug == 'workflow-utilities'


def test_should_converge_duplicate_override_rules_when_a_category_is_applied(
    admin_client: Client,
) -> None:
    # `update_or_create` would raise MultipleObjectsReturned here: `pattern`
    # is not unique, and the admin screen's rules panel accepts any pattern.
    make_package(name='bamtools', domain_slug='uncategorised')
    pattern = categories.override_pattern('bamtools')
    for _ in range(2):
        CategoryRule.objects.create(
            pattern=pattern,
            rule_type=CategoryRuleType.REGEX,
            domain=_domain('radio-astronomy'),
            priority=categories.OVERRIDE_RULE_PRIORITY,
        )

    categorise(admin_client, pkg='bamtools', domain_slug='bioinformatics')

    assert [r.domain.slug for r in override_rules()] == ['bioinformatics', 'bioinformatics']


def test_should_leave_a_rule_with_the_same_pattern_in_another_band_alone(
    admin_client: Client,
) -> None:
    make_package(name='casa', domain_slug='uncategorised')
    hand_authored = CategoryRule.objects.create(
        pattern=categories.override_pattern('casa'),
        rule_type=CategoryRuleType.REGEX,
        domain=_domain('workflow-utilities'),
        priority=300,
    )

    categorise(admin_client, pkg='casa', domain_slug='bioinformatics')

    hand_authored.refresh_from_db()
    assert hand_authored.domain.slug == 'workflow-utilities'
    assert [r.domain.slug for r in override_rules()] == ['bioinformatics']


def test_should_leave_everything_alone_when_the_posted_domain_is_unknown(
    admin_client: Client,
) -> None:
    package = make_package(name='bamtools', domain_slug='uncategorised')

    response = categorise(admin_client, pkg='bamtools', domain_slug='no-such-domain')

    package.refresh_from_db()
    assert response.status_code == 200  # type: ignore[attr-defined]
    assert package.domain.slug == 'uncategorised'
    assert override_rules() == []


def test_should_leave_everything_alone_when_the_package_name_is_too_long_to_store_as_a_pattern(
    admin_client: Client,
) -> None:
    # `^name(?: |$)` adds 7 characters, so a name at CharField's own ceiling
    # cannot be stored as a pattern. Refused by the same `full_clean` the
    # admin screen's `add rule` form uses, rather than as a DataError 500.
    long_name = 'a' * 200
    package = make_package(name=long_name, domain_slug='uncategorised')

    response = categorise(admin_client, pkg=long_name, domain_slug='bioinformatics')

    package.refresh_from_db()
    assert response.status_code == 200  # type: ignore[attr-defined]
    assert package.domain.slug == 'uncategorised'
    assert override_rules() == []


def test_should_leave_everything_alone_when_the_catalogue_has_no_packages(
    admin_client: Client,
) -> None:
    response = categorise(admin_client, pkg='nothing', domain_slug='bioinformatics')

    assert response.status_code == 200  # type: ignore[attr-defined]
    assert override_rules() == []


# ---- the response and the screen state ----------------------------------


def test_should_re_render_the_detail_pane_with_the_new_breadcrumb_when_a_category_is_applied(
    admin_client: Client,
) -> None:
    make_package(name='bamtools', domain_slug='uncategorised', versions=('2.5.2',))

    response = categorise(admin_client, pkg='bamtools', domain_slug='bioinformatics')

    assert 'Bioinformatics / bamtools / 2.5.2' in response.content.decode()  # type: ignore[attr-defined]


def test_should_swap_the_left_column_out_of_band_when_a_category_is_applied(
    admin_client: Client,
) -> None:
    make_package(name='bamtools', domain_slug='uncategorised')

    response = categorise(admin_client, pkg='bamtools', domain_slug='bioinformatics')

    left = left_pane_of(response.content.decode())  # type: ignore[attr-defined]
    assert 'hx-swap-oob="true"' in left


def test_should_move_the_package_between_the_accordion_counts_when_a_category_is_applied(
    admin_client: Client,
) -> None:
    make_package(name='bamtools', domain_slug='uncategorised')
    before = domain_count_in(
        left_pane_of(admin_client.get(CATALOG_URL).content.decode()), 'bioinformatics'
    )

    response = categorise(admin_client, pkg='bamtools', domain_slug='bioinformatics')

    left = left_pane_of(response.content.decode())  # type: ignore[attr-defined]
    assert before == '0'
    assert domain_count_in(left, 'bioinformatics') == '1'
    assert domain_count_in(left, 'uncategorised') == '0'


def test_should_keep_the_live_query_when_a_category_is_applied_mid_search(
    admin_client: Client,
) -> None:
    """The regression guard for state arriving split across URL and body.

    `q` reaches this endpoint in the body, because `hx-include` on a POST
    encodes there. Reading `request.GET` alone would drop it, and the
    out-of-band left column would flip out of result-list mode under the user.
    """
    make_package(name='bamtools', domain_slug='uncategorised')

    response = admin_client.post(
        f'{CATEGORISE_URL}?pkg=bamtools',
        {'categorise_domain': 'bioinformatics', 'q': 'bamtools'},
        **ADMIN_HTMX,
    )

    left = left_pane_of(response.content.decode())
    assert 'data-mode="search"' in left
    assert pushed_state(response)['q'] == ['bamtools']


def test_should_not_name_the_categorise_field_after_the_open_domain_key() -> None:
    """The invariant stated directly, because the collision is silent.

    `_KEY_DOMAIN` is the open accordion row. If the categorise select were
    named the same thing, `_post_over_get` would layer the assigned domain over
    it — a valid slug, so nothing would complain and a different accordion row
    would open and stick.
    """
    assert views_catalog._KEY_CATEGORISE_DOMAIN != views_catalog._KEY_DOMAIN


def test_should_keep_the_open_domain_when_a_category_is_applied(
    admin_client: Client,
) -> None:
    """`categorise_domain` is not `domain`, and this is why.

    `domain` is the OPEN ACCORDION ROW. The body is layered over the query
    string, so a select named `domain` would overwrite that state with the
    domain being assigned — a valid slug, so it would stick in `HX-Push-Url`.
    """
    make_package(name='bamtools', domain_slug='uncategorised')

    response = categorise(
        admin_client, pkg='bamtools', domain_slug='bioinformatics', domain='workflow-utilities'
    )

    assert pushed_state(response)['domain'] == ['workflow-utilities']


def test_should_keep_the_rest_of_the_state_when_a_category_is_applied(
    admin_client: Client,
) -> None:
    make_package(
        name='bamtools',
        domain_slug='uncategorised',
        versions=('2.5.1', '2.5.2'),
        binaries=('bamtools',),
        manpages=('bamtools',),
    )

    response = categorise(
        admin_client,
        pkg='bamtools',
        domain_slug='bioinformatics',
        src=SoftwareKind.MODULE,
        has_man='1',
        version='2.5.1',
        tab='bin',
    )

    state = pushed_state(response)
    assert state['src'] == [SoftwareKind.MODULE]
    assert state['has_man'] == ['1']
    assert state['version'] == ['2.5.1']
    assert state['tab'] == ['bin']


def test_should_redirect_to_the_canonical_url_when_a_category_is_posted_without_htmx(
    admin_client: Client,
) -> None:
    package = make_package(name='bamtools', domain_slug='uncategorised')

    response = categorise(admin_client, pkg='bamtools', domain_slug='bioinformatics', htmx=False)

    package.refresh_from_db()
    assert response.status_code == 302  # type: ignore[attr-defined]
    assert 'pkg=bamtools' in response['Location']  # type: ignore[index]
    assert package.domain.slug == 'bioinformatics'
