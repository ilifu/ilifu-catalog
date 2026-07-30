"""Tests for `ilifu_catalog.software.search`.

Every test here needs a real Postgres — `Package.search_vector` and
`Binary.search_vector` are maintained by a database trigger (see the 0004
migration's docstring), not by `search.py` or by Django signals, so there is
no way to exercise this module against SQLite or against mocked queries. Each
test writes rows through the ORM exactly as ingest or an admin action would,
and asserts on what `search()`/`check_name_exists()` return — which is also
how the trigger itself gets proven correct, since nothing here talks to it
directly.
"""

from __future__ import annotations

import pytest
from django.utils import timezone

from ilifu_catalog.software.models import (
    Binary,
    BinaryDiscoveryMethod,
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
from ilifu_catalog.software.search import (
    BinaryHit,
    FacetCounts,
    LibraryHit,
    PackageHit,
    SearchResult,
    check_name_exists,
    search,
)

pytestmark = pytest.mark.django_db


# --------------------------------------------------------------------------
# fixtures
# --------------------------------------------------------------------------


def _make_domain(slug: str = 'search-domain', name: str = 'Search Domain') -> Domain:
    # NOTE: not one of the seeded `DEFAULT_DOMAINS` slugs — those already
    # exist in every test's starting state via the 0003 data migration.
    return Domain.objects.create(name=name, slug=slug, display_order=90)


def _make_scan_root(kind: str = SoftwareKind.MODULE, path: str = '/software/modules') -> ScanRoot:
    return ScanRoot.objects.get_or_create(path=path, kind=kind)[0]


def _make_package(
    domain: Domain,
    *,
    name: str,
    slug: str | None = None,
    source: str = SoftwareKind.MODULE,
    blurb: str = '',
) -> Package:
    return Package.objects.create(
        slug=slug or name,
        name=name,
        domain=domain,
        source=source,
        blurb=blurb,
    )


def _make_module_version(package: Package, scan_root: ScanRoot, *, version: str = '1.0') -> Version:
    return Version.objects.create(
        package=package,
        scan_root=scan_root,
        version=version,
        prefix=f'/software/{package.slug}/{version}',
        modulefile=f'/software/lua/{package.slug}/{version}.lua',
        record_type=SoftwareKind.MODULE,
        binaries_discovered_via=BinaryDiscoveryMethod.MODULE_PATH_WALK,
        manpages_discovered_via=ManPageDiscoveryMethod.MODULE_MANPATH_WALK,
        last_scanned=timezone.now(),
    )


def _make_container_version(
    package: Package, scan_root: ScanRoot, *, version: str = '1.0'
) -> Version:
    return Version.objects.create(
        package=package,
        scan_root=scan_root,
        version=version,
        image_path=f'/containers/{package.slug}.sif',
        image_digest=f'sha256:{package.slug}',
        record_type=SoftwareKind.CONTAINER,
        binaries_discovered_via=BinaryDiscoveryMethod.CONTAINER_PATH_WALK,
        manpages_discovered_via=ManPageDiscoveryMethod.CONTAINER_MANPATH_WALK,
        last_scanned=timezone.now(),
    )


def _make_binary(version: Version, *, name: str, has_man: bool = False) -> Binary:
    return Binary.objects.create(version=version, name=name, path=f'/bin/{name}', has_man=has_man)


def _make_library(
    version: Version,
    *,
    name: str,
    library_version: str = '1.0',
    ecosystem: str = LibraryEcosystem.PYTHON,
) -> Library:
    return Library.objects.create(
        version=version, ecosystem=ecosystem, name=name, library_version=library_version
    )


def _make_manpage(
    version: Version, *, name: str, section: int = 1, roff: str = '', rendered_html: str = ''
) -> ManPage:
    return ManPage.objects.create(
        version=version,
        name=name,
        section=section,
        roff_source=roff or f'.TH {name.upper()} {section}\n',
        rendered_html=rendered_html,
    )


# --------------------------------------------------------------------------
# search(): empty query
# --------------------------------------------------------------------------


def test_should_return_an_empty_result_when_query_is_blank() -> None:
    result = search('   ')

    assert result == SearchResult(query='   ', hits=(), facets=FacetCounts(0, 0, 0, 0))


# --------------------------------------------------------------------------
# search(): matching package names, blurbs, binaries, man page text
# --------------------------------------------------------------------------


def test_should_match_a_package_by_name() -> None:
    domain = _make_domain()
    package = _make_package(domain, name='bwa-meth', blurb='Bisulfite aligner')
    _make_module_version(package, _make_scan_root())

    result = search('bwa-meth')

    assert len(result.hits) == 1
    hit = result.hits[0]
    assert isinstance(hit, PackageHit)
    assert hit.package_id == package.pk
    assert hit.slug == package.slug
    assert hit.name == 'bwa-meth'
    assert hit.version_count == 1
    assert hit.domain_name == domain.name


def test_should_match_a_package_by_blurb_when_the_name_does_not_match() -> None:
    domain = _make_domain()
    package = _make_package(domain, name='mytool', blurb='performs sequence alignment tasks')
    _make_module_version(package, _make_scan_root())

    result = search('alignment')

    assert [hit.name for hit in result.hits] == ['mytool']


def test_should_return_a_binary_hit_as_a_first_class_result() -> None:
    domain = _make_domain()
    package = _make_package(domain, name='samtools', slug='samtools')
    version = _make_module_version(package, _make_scan_root(), version='1.19')
    _make_binary(version, name='bwa-mem-align', has_man=True)

    result = search('bwa-mem-align')

    assert len(result.hits) == 1
    hit = result.hits[0]
    assert isinstance(hit, BinaryHit)
    assert hit.name == 'bwa-mem-align'
    assert hit.has_man is True
    assert hit.package_id == package.pk
    assert hit.package_slug == 'samtools'
    assert hit.package_name == 'samtools'
    assert hit.version_id == version.pk
    assert hit.version == '1.19'


def test_should_return_a_library_hit_as_a_first_class_result() -> None:
    """`numpy` is what someone types, and nothing is *named* numpy.

    It lives inside `python/3.13.2`, and a result list that could not say so
    would answer "no such software" to a question whose answer is
    `module load python/3.13.2`. Same rule the design already states for
    binaries.
    """
    domain = _make_domain()
    package = _make_package(domain, name='python', slug='python')
    version = _make_module_version(package, _make_scan_root(), version='3.13.2')
    _make_library(version, name='numpy', library_version='2.2.6')

    result = search('numpy')

    assert len(result.hits) == 1
    hit = result.hits[0]
    assert isinstance(hit, LibraryHit)
    assert hit.name == 'numpy'
    assert hit.ecosystem == LibraryEcosystem.PYTHON
    assert hit.library_version == '2.2.6'
    assert hit.package_slug == 'python'
    assert hit.package_name == 'python'
    assert hit.version_id == version.pk
    assert hit.version == '3.13.2'


def test_should_find_a_library_by_a_prefix_of_its_name() -> None:
    # Search-as-you-type: `ggpl` has to reach `ggplot2` before the last two
    # characters are typed, and full-text search alone would not — `ggplot2`
    # stems to its own lexeme.
    domain = _make_domain()
    package = _make_package(domain, name='R', slug='r')
    version = _make_module_version(package, _make_scan_root(), version='4.4.1')
    _make_library(version, name='ggplot2', ecosystem=LibraryEcosystem.R, library_version='3.5.1')

    result = search('ggpl')

    assert [hit.name for hit in result.hits] == ['ggplot2']


def test_should_filter_library_hits_by_source() -> None:
    domain = _make_domain()
    package = _make_package(domain, name='python', slug='python')
    version = _make_module_version(package, _make_scan_root(), version='3.13.2')
    _make_library(version, name='numpy', library_version='2.2.6')

    assert search('numpy', source=SoftwareKind.MODULE).hits
    assert not search('numpy', source=SoftwareKind.CONTAINER).hits


def test_should_return_no_library_hits_when_filtering_to_documented_results() -> None:
    """The `has man` chip promises documentation, and a library has none.

    Its docs are `?numpy` in a REPL or a website, never a man page. Answering
    with libraries because their *enclosing version* has man pages would let
    the one chip whose job is guaranteeing documentation return rows that
    carry none.
    """
    domain = _make_domain()
    package = _make_package(domain, name='python', slug='python')
    version = _make_module_version(package, _make_scan_root(), version='3.13.2')
    _make_library(version, name='numpy', library_version='2.2.6')
    _make_manpage(version, name='numpy')

    result = search('numpy', has_man_only=True)

    assert not [hit for hit in result.hits if isinstance(hit, LibraryHit)]


def test_should_leave_libraries_out_of_the_documented_facet_count() -> None:
    # The facet has to describe the list the filter would produce, or it
    # promises results the filter then refuses to show.
    domain = _make_domain()
    package = _make_package(domain, name='python', slug='python')
    version = _make_module_version(package, _make_scan_root(), version='3.13.2')
    _make_library(version, name='numpy', library_version='2.2.6')

    facets = search('numpy').facets

    assert facets is not None
    assert facets.all_sources == 1
    assert facets.module == 1
    assert facets.has_man == 0


def test_should_not_offer_a_library_as_an_existing_name_on_the_request_form() -> None:
    """Requesting `pandas` must not be told it already exists.

    It is vendored inside one Python install, which is true and sometimes
    useful — but as a duplicate warning it would suppress a legitimate request
    for a standalone module. Deciding needs the ops team, so `claims.py` and
    the request form stay untouched.
    """
    domain = _make_domain()
    package = _make_package(domain, name='python', slug='python')
    version = _make_module_version(package, _make_scan_root(), version='3.13.2')
    _make_library(version, name='pandas', library_version='2.2.3')

    assert check_name_exists('pandas') == ()


def test_should_match_man_page_text() -> None:
    domain = _make_domain()
    package = _make_package(domain, name='casa')
    version = _make_module_version(package, _make_scan_root())
    _make_manpage(
        version,
        name='casa',
        rendered_html='<h1>NAME</h1><p>casa performs radio interferometry calibration</p>',
    )

    result = search('interferometry')

    assert [hit.name for hit in result.hits] == ['casa']


def test_should_match_man_page_text_from_raw_roff_when_rendering_failed() -> None:
    # `rendered_html` is blank when mandoc could not render the page
    # (`ManPage.rendered_html` default `''`) — the trigger must fall back to
    # `roff_source` rather than indexing nothing at all.
    domain = _make_domain()
    package = _make_package(domain, name='oddtool')
    version = _make_module_version(package, _make_scan_root())
    _make_manpage(
        version,
        name='oddtool',
        roff='.TH ODDTOOL 1\n.SH NAME\noddtool - a peculiar gizmoflange utility\n',
        rendered_html='',
    )

    result = search('gizmoflange')

    assert [hit.name for hit in result.hits] == ['oddtool']


def test_should_find_no_hits_for_a_query_matching_nothing() -> None:
    domain = _make_domain()
    package = _make_package(domain, name='samtools')
    _make_module_version(package, _make_scan_root())

    result = search('completely-unrelated-search-term')

    assert result.hits == ()


# --------------------------------------------------------------------------
# search(): ranking
# --------------------------------------------------------------------------


def test_should_rank_exact_package_name_match_above_a_manpage_only_mention() -> None:
    domain = _make_domain()
    scan_root = _make_scan_root()

    exact = _make_package(domain, name='blast', slug='blast-pkg')
    _make_module_version(exact, scan_root)

    mentions_only = _make_package(domain, name='other-tool', slug='other-tool', blurb='unrelated')
    other_version = _make_module_version(mentions_only, scan_root, version='2.0')
    # Many repetitions of the term, entirely inside man page text (weight C),
    # to make sure raw term frequency cannot out-rank an exact name (weight A).
    mention_text = ' '.join(['blast'] * 50) + ' see also the blast aligner for details'
    _make_manpage(other_version, name='other-tool', rendered_html=f'<p>{mention_text}</p>')

    result = search('blast')

    assert [hit.name for hit in result.hits] == ['blast', 'other-tool']


def test_should_rank_a_prefix_name_match_above_a_blurb_only_match() -> None:
    domain = _make_domain()
    scan_root = _make_scan_root()

    prefix_match = _make_package(domain, name='blastn', slug='blastn')
    _make_module_version(prefix_match, scan_root)

    blurb_match = _make_package(
        domain, name='aligner-tool', slug='aligner-tool', blurb='wraps the blast algorithm'
    )
    _make_module_version(blurb_match, scan_root, version='2.0')

    result = search('blast')

    assert [hit.name for hit in result.hits] == ['blastn', 'aligner-tool']


def test_should_interleave_package_and_binary_hits_by_rank() -> None:
    domain = _make_domain()
    scan_root = _make_scan_root()

    exact_package = _make_package(domain, name='shared-term', slug='shared-term-pkg')
    _make_module_version(exact_package, scan_root)

    other_package = _make_package(domain, name='other', slug='other-pkg', blurb='')
    other_version = _make_module_version(other_package, scan_root, version='2.0')
    exact_binary = _make_binary(other_version, name='shared-term')

    result = search('shared-term')

    assert [(type(hit).__name__, hit.name) for hit in result.hits] == [
        ('PackageHit', 'shared-term'),
        ('BinaryHit', 'shared-term'),
    ]
    assert result.hits[1].binary_id == exact_binary.pk  # type: ignore[union-attr]


# --------------------------------------------------------------------------
# search(): filters
# --------------------------------------------------------------------------


def test_should_filter_package_hits_by_source() -> None:
    domain = _make_domain()
    module_root = _make_scan_root(kind=SoftwareKind.MODULE, path='/software/modules')
    container_root = _make_scan_root(kind=SoftwareKind.CONTAINER, path='/software/containers')

    module_package = _make_package(
        domain, name='gromacs', slug='gromacs-module', source=SoftwareKind.MODULE
    )
    _make_module_version(module_package, module_root)

    container_package = _make_package(
        domain, name='gromacs', slug='gromacs-container', source=SoftwareKind.CONTAINER
    )
    _make_container_version(container_package, container_root)

    module_only = search('gromacs', source=SoftwareKind.MODULE)
    container_only = search('gromacs', source=SoftwareKind.CONTAINER)
    both = search('gromacs')

    assert [hit.slug for hit in module_only.hits] == ['gromacs-module']  # type: ignore[union-attr]
    assert [hit.slug for hit in container_only.hits] == ['gromacs-container']  # type: ignore[union-attr]
    assert len(both.hits) == 2


def test_should_filter_binary_hits_by_source() -> None:
    domain = _make_domain()
    module_root = _make_scan_root(kind=SoftwareKind.MODULE, path='/software/modules')
    container_root = _make_scan_root(kind=SoftwareKind.CONTAINER, path='/software/containers')

    module_package = _make_package(domain, name='mod-pkg', source=SoftwareKind.MODULE)
    module_version = _make_module_version(module_package, module_root)
    _make_binary(module_version, name='sharedbin')

    container_package = _make_package(
        domain, name='sif-pkg', slug='sif-pkg', source=SoftwareKind.CONTAINER
    )
    container_version = _make_container_version(container_package, container_root)
    _make_binary(container_version, name='sharedbin')

    module_only = search('sharedbin', source=SoftwareKind.MODULE)

    assert len(module_only.hits) == 1
    assert module_only.hits[0].source == SoftwareKind.MODULE  # type: ignore[union-attr]


def test_should_filter_to_hits_that_have_a_man_page_when_has_man_only_is_set() -> None:
    domain = _make_domain()
    scan_root = _make_scan_root()

    documented = _make_package(domain, name='documented-tool', slug='documented-tool')
    documented_version = _make_module_version(documented, scan_root)
    _make_manpage(documented_version, name='documented-tool')

    undocumented = _make_package(domain, name='undocumented-tool', slug='undocumented-tool')
    undocumented_version = _make_module_version(undocumented, scan_root, version='2.0')
    _make_binary(undocumented_version, name='undocumented-tool-bin', has_man=False)

    result = search('tool', has_man_only=True)

    assert [hit.name for hit in result.hits] == ['documented-tool']


def test_should_include_a_binary_hit_with_a_man_page_when_has_man_only_is_set() -> None:
    domain = _make_domain()
    scan_root = _make_scan_root()
    package = _make_package(domain, name='toolbox')
    version = _make_module_version(package, scan_root)
    _make_binary(version, name='documented-bin', has_man=True)
    _make_binary(version, name='undocumented-bin', has_man=False)

    result = search('bin', has_man_only=True)

    assert [hit.name for hit in result.hits if isinstance(hit, BinaryHit)] == ['documented-bin']


# --------------------------------------------------------------------------
# search(): facets
# --------------------------------------------------------------------------


def test_should_compute_facet_counts_from_the_same_query() -> None:
    domain = _make_domain()
    module_root = _make_scan_root(kind=SoftwareKind.MODULE, path='/software/modules')
    container_root = _make_scan_root(kind=SoftwareKind.CONTAINER, path='/software/containers')

    module_package = _make_package(
        domain, name='blast', slug='blast-module', source=SoftwareKind.MODULE
    )
    module_version = _make_module_version(module_package, module_root)
    _make_manpage(module_version, name='blast')

    container_package = _make_package(
        domain, name='blast', slug='blast-container', source=SoftwareKind.CONTAINER
    )
    _make_container_version(container_package, container_root)

    result = search('blast')

    assert result.facets == FacetCounts(all_sources=2, module=1, container=1, has_man=1)


def test_should_return_no_facet_counts_when_the_caller_opts_out() -> None:
    domain = _make_domain()
    package = _make_package(domain, name='blast')
    _make_module_version(package, _make_scan_root())

    result = search('blast', with_facets=False)

    assert result.hits
    assert result.facets is None


def test_should_run_no_facet_count_queries_when_the_caller_opts_out(
    django_assert_max_num_queries: object,
) -> None:
    """The catalog screen runs `search()` on every keystroke and never draws a facet.

    The facet `COUNT`s nothing rendered were the expensive part: unlike the
    hit queries they carry no `LIMIT`, so each one scans the whole match set.
    Without them the cost is one bounded query per result kind — three now
    that libraries are searchable, and it stays proportional to the kinds
    rather than to the size of the catalogue.
    """
    domain = _make_domain()
    package = _make_package(domain, name='blast')
    _make_module_version(package, _make_scan_root())

    with django_assert_max_num_queries(3) as captured:  # type: ignore[operator]
        search('blast', with_facets=False)

    assert [q['sql'] for q in captured.captured_queries if 'COUNT(*)' in q['sql'].upper()] == []


def test_should_not_count_hits_matching_a_different_query_in_the_facets() -> None:
    domain = _make_domain()
    scan_root = _make_scan_root()
    package = _make_package(domain, name='blast')
    _make_module_version(package, scan_root)
    other_package = _make_package(domain, name='completely-different', slug='other')
    _make_module_version(other_package, scan_root, version='2.0')

    result = search('blast')

    assert result.facets.all_sources == 1


# --------------------------------------------------------------------------
# search(): limit
# --------------------------------------------------------------------------


def test_should_return_no_hits_when_the_query_is_only_a_null_byte() -> None:
    # `?q=%00` is a query string a browser or a crawler can send, and it
    # reaches `search()` as a real NUL character. Postgres text columns
    # cannot hold one, so passing it through as a bind parameter raises
    # `DataError` — a 500 on a search-as-you-type field, from one keystroke.
    assert search('\x00').hits == ()


def test_should_still_match_when_the_query_carries_an_embedded_null_byte() -> None:
    domain = _make_domain()
    package = _make_package(domain, name='blast', slug='blast')
    _make_module_version(package, _make_scan_root())

    result = search('bla\x00st')

    assert [hit.name for hit in result.hits] == ['blast']


def test_should_still_find_a_match_when_the_candidate_name_carries_a_null_byte() -> None:
    domain = _make_domain()
    _make_package(domain, name='bwa-meth', slug='bwa-meth')

    assert [match.name for match in check_name_exists('bwa\x00-meth')] == ['bwa-meth']


def test_should_ask_the_database_for_no_more_rows_than_the_limit() -> None:
    # The design's left pane shows at most 14 results and filters on every
    # keystroke. Slicing the *materialised list* instead of the queryset
    # means a one-character query fetches every package and every binary in
    # the catalogue into Python before throwing all but 14 away.
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    domain = _make_domain()
    scan_root = _make_scan_root()
    for index in range(20):
        package = _make_package(
            domain, name=f'toolkit-{index}', slug=f'toolkit-{index}', blurb='toolkit utility'
        )
        version = _make_module_version(package, scan_root)
        _make_binary(version, name=f'toolkit-bin-{index}')

    with CaptureQueriesContext(connection) as captured:
        search('toolkit', limit=5)

    row_queries = [
        query['sql']
        for query in captured.captured_queries
        if query['sql'].startswith('SELECT') and 'COUNT(*)' not in query['sql']
    ]
    assert row_queries, 'expected the package and binary row queries to be captured'
    assert all('LIMIT 5' in sql for sql in row_queries), (
        'a row query fetched more than `limit` rows:\n' + '\n\n'.join(row_queries)
    )


def test_should_cap_results_at_the_limit_parameter() -> None:
    domain = _make_domain()
    scan_root = _make_scan_root()
    for index in range(20):
        package = _make_package(
            domain, name=f'toolkit-{index}', slug=f'toolkit-{index}', blurb='toolkit utility'
        )
        _make_module_version(package, scan_root)

    result = search('toolkit', limit=5)

    assert len(result.hits) == 5


# --------------------------------------------------------------------------
# search(): the database trigger keeps search_vector fresh
# --------------------------------------------------------------------------


def test_should_index_binaries_written_via_bulk_create() -> None:
    # Regression guard for the trigger-vs-signal decision: `ingest.py`'s
    # `_sync_binaries` uses `bulk_create`, which Django does not send
    # `post_save` for. If vector maintenance ever moved to a Django signal,
    # this test would start failing while every hand-written `.create()` test
    # above kept passing.
    domain = _make_domain()
    package = _make_package(domain, name='bcftools')
    version = _make_module_version(package, _make_scan_root())

    Binary.objects.bulk_create(
        [Binary(version=version, name='bcftools-bulk', path='/bin/bcftools-bulk')]
    )

    result = search('bcftools-bulk')

    assert [hit.name for hit in result.hits] == ['bcftools-bulk']


def _ingest_one_package(scan_root: ScanRoot, *, blurb: str, man_term: str) -> None:
    """Apply a one-package snapshot through the real `apply_snapshot` pipeline."""
    from ilifu_catalog.software.ingest import apply_snapshot
    from ilifu_catalog.software.manpages import ManpageRenderResult
    from ilifu_contracts.snapshot import (
        BinaryPayload,
        ManPagePayload,
        PackagePayload,
        SnapshotOpen,
        VersionPayload,
    )

    apply_snapshot(
        scan_root=scan_root,
        declaration=SnapshotOpen(
            root=scan_root.path,
            kind='module',
            scanned_at=timezone.now(),
            collector_version='test',
        ),
        packages=[
            PackagePayload(
                name='ingested-tool',
                blurb=blurb,
                versions=[
                    VersionPayload(
                        version='3.1',
                        prefix='/opt/ingested-tool/3.1',
                        modulefile='/opt/lua/ingested-tool/3.1.lua',
                        binaries=[
                            BinaryPayload(
                                name='ingested-bin', path='/opt/ingested-tool/3.1/bin/ingested-bin'
                            )
                        ],
                        manpages=[
                            ManPagePayload(
                                name='ingested-tool',
                                section=1,
                                roff=f'.TH INGESTED 1\n.SH NAME\ningested-tool - {man_term}\n',
                            )
                        ],
                    )
                ],
            )
        ],
        render=lambda roff: ManpageRenderResult(html=f'<p>{man_term}</p>', error=None),
    )


def test_should_index_everything_a_real_ingest_run_writes() -> None:
    # The other trigger tests write rows by hand. This one goes through
    # `apply_snapshot` — the only writer the catalogue actually has — so a
    # future change to how ingest writes (a `bulk_update`, a raw `UPDATE`,
    # a different ordering of package/manpage inserts) is caught here rather
    # than by a user searching for software that is installed but unfindable.
    scan_root = ScanRoot.objects.create(path='/ingest/search', kind=SoftwareKind.MODULE)

    _ingest_one_package(scan_root, blurb='handles blurbterm processing', man_term='manualterm')

    assert [hit.name for hit in search('ingested-tool').hits][0] == 'ingested-tool'
    assert any(hit.name == 'ingested-bin' for hit in search('ingested-bin').hits)
    assert any(hit.name == 'ingested-tool' for hit in search('blurbterm').hits)
    assert any(hit.name == 'ingested-tool' for hit in search('manualterm').hits)


def test_should_drop_stale_man_text_when_a_rescan_replaces_the_man_page() -> None:
    scan_root = ScanRoot.objects.create(path='/ingest/rescan', kind=SoftwareKind.MODULE)
    _ingest_one_package(scan_root, blurb='first blurb', man_term='oldmanualterm')
    assert any(hit.name == 'ingested-tool' for hit in search('oldmanualterm').hits)

    _ingest_one_package(scan_root, blurb='second blurb', man_term='newmanualterm')

    assert search('oldmanualterm').hits == ()
    assert any(hit.name == 'ingested-tool' for hit in search('newmanualterm').hits)


def test_should_reindex_a_package_when_its_blurb_is_updated() -> None:
    domain = _make_domain()
    package = _make_package(domain, name='mytool', blurb='')
    _make_module_version(package, _make_scan_root())
    assert search('newkeyword').hits == ()

    package.blurb = 'now contains newkeyword'
    package.save(update_fields=['blurb'])

    assert [hit.name for hit in search('newkeyword').hits] == ['mytool']


def test_should_drop_a_package_from_man_text_search_when_its_manpage_is_deleted() -> None:
    domain = _make_domain()
    package = _make_package(domain, name='casa2', slug='casa2')
    version = _make_module_version(package, _make_scan_root())
    manpage = _make_manpage(
        version, name='casa2', rendered_html='<p>calibration pipeline steps</p>'
    )
    assert [hit.name for hit in search('calibration').hits] == ['casa2']

    manpage.delete()

    assert search('calibration').hits == ()


# --------------------------------------------------------------------------
# check_name_exists()
# --------------------------------------------------------------------------


def test_should_find_an_exact_case_insensitive_package_name_match() -> None:
    domain = _make_domain()
    _make_package(domain, name='bwa-meth', slug='bwa-meth')

    matches = check_name_exists('BWA-METH')

    assert any(match.kind == 'package' and match.name == 'bwa-meth' for match in matches)


def test_should_find_a_fuzzy_typo_match_via_trigram_similarity() -> None:
    domain = _make_domain()
    _make_package(domain, name='bioconductor', slug='bioconductor')

    matches = check_name_exists('byoconductor')

    assert any(match.name == 'bioconductor' for match in matches)


def test_should_find_a_binary_name_match() -> None:
    domain = _make_domain()
    package = _make_package(domain, name='samtools')
    version = _make_module_version(package, _make_scan_root())
    _make_binary(version, name='bcftools')

    matches = check_name_exists('bcftools')

    assert any(match.kind == 'binary' and match.name == 'bcftools' for match in matches)


def test_should_return_no_matches_for_a_genuinely_new_name() -> None:
    domain = _make_domain()
    _make_package(domain, name='samtools')

    matches = check_name_exists('a-totally-novel-package-xyz123')

    assert matches == ()


def test_should_return_no_matches_for_a_blank_candidate_name() -> None:
    assert check_name_exists('   ') == ()


def test_should_order_matches_by_similarity_descending() -> None:
    domain = _make_domain()
    _make_package(domain, name='bioconductor', slug='bioconductor')
    _make_package(domain, name='bioconductors-extra', slug='bioconductors-extra')

    matches = check_name_exists('bioconductor')

    assert matches[0].name == 'bioconductor'
    assert matches[0].similarity >= matches[-1].similarity


def test_should_respect_the_limit_parameter() -> None:
    domain = _make_domain()
    for index in range(10):
        _make_package(domain, name=f'sametool-{index}', slug=f'sametool-{index}')

    matches = check_name_exists('sametool', limit=3)

    assert len(matches) == 3


class TestCollapsingLibraryHits:
    """One row per library, not one per version that installs it.

    A library hit is joined to the version whose prefix holds it, and on the
    real cluster 19 python versions each install `numpy`. Uncollapsed, a
    search for a common library returns 19 rows that read identically, all
    sharing one rank, sorted adjacently — so they fill the result list and
    push out the package hits that answer the question better. The facet
    counts inherit the same multiplier and report thousands for an ordinary
    query.

    Binaries have the same shape, but ~10 per version rather than ~2000, so
    the same structure that is a wart there is a broken result list here.
    """

    def test_should_return_one_hit_when_many_versions_install_the_same_library(self) -> None:
        domain = _make_domain()
        package = _make_package(domain, name='python', slug='python')
        scan_root = _make_scan_root()
        for version_number in ('3.11.9', '3.12.4', '3.13.2'):
            version = _make_module_version(package, scan_root, version=version_number)
            _make_library(version, name='numpy', library_version='2.2.6')

        result = search('numpy')

        library_hits = [hit for hit in result.hits if isinstance(hit, LibraryHit)]
        assert len(library_hits) == 1

    def test_should_name_the_newest_version_that_installs_the_library(self) -> None:
        """Which of the duplicates survives is the answer the user acts on.

        The row says `in python/X` and someone types `module load python/X`.
        Naming an older version because it happened to sort first in the
        collapse would send them to an install they have no reason to prefer.
        """
        domain = _make_domain()
        package = _make_package(domain, name='python', slug='python')
        scan_root = _make_scan_root()
        # Created oldest-last so insertion order cannot be what makes this pass.
        for version_number in ('3.13.2', '3.9.1', '3.12.4'):
            version = _make_module_version(package, scan_root, version=version_number)
            _make_library(version, name='numpy', library_version='2.2.6')

        result = search('numpy')

        library_hits = [hit for hit in result.hits if isinstance(hit, LibraryHit)]
        assert [hit.version for hit in library_hits] == ['3.13.2']

    def test_should_keep_both_when_the_same_name_exists_in_two_ecosystems(self) -> None:
        # The collapse key is `(ecosystem, name)`, not `name`: an R library
        # and a Python distribution sharing a name are different software,
        # and answering with one of them would be wrong half the time.
        domain = _make_domain()
        package = _make_package(domain, name='python', slug='python')
        version = _make_module_version(package, _make_scan_root(), version='3.13.2')
        _make_library(version, name='arrow', library_version='1.3.0')
        _make_library(version, name='arrow', ecosystem=LibraryEcosystem.R, library_version='14.0.0')

        result = search('arrow')

        library_hits = [hit for hit in result.hits if isinstance(hit, LibraryHit)]
        assert {hit.ecosystem for hit in library_hits} == {
            LibraryEcosystem.PYTHON,
            LibraryEcosystem.R,
        }

    def test_should_keep_both_when_two_packages_install_the_same_library(self) -> None:
        # `numpy` in `python` and `numpy` in `python-ml` are two different
        # answers to "where do I get numpy", and collapsing across packages
        # would hide one of them.
        domain = _make_domain()
        scan_root = _make_scan_root()
        for package_name in ('python', 'python-ml'):
            package = _make_package(domain, name=package_name, slug=package_name)
            version = _make_module_version(package, scan_root, version='3.13.2')
            _make_library(version, name='numpy', library_version='2.2.6')

        result = search('numpy')

        library_hits = [hit for hit in result.hits if isinstance(hit, LibraryHit)]
        assert {hit.package_name for hit in library_hits} == {'python', 'python-ml'}

    def test_should_count_a_library_once_in_the_facets_however_many_versions_hold_it(self) -> None:
        domain = _make_domain()
        package = _make_package(domain, name='python', slug='python')
        scan_root = _make_scan_root()
        for version_number in ('3.11.9', '3.12.4', '3.13.2'):
            version = _make_module_version(package, scan_root, version=version_number)
            _make_library(version, name='numpy', library_version='2.2.6')

        result = search('numpy', with_facets=True)

        assert result.facets is not None
        # One library, and the package `python` does not match the query.
        assert result.facets.all_sources == 1
