"""Tests for the snapshot diff engine.

The three properties the whole full-snapshot design rests on get the heaviest
coverage here, because a bug in any of them is silent rather than loud:

* **idempotency** — re-applying an identical snapshot must write no change
  events and must not even re-render a man page;
* **removal detection** — anything present in the database but absent from
  the snapshot for that root disappears (this is the entire reason for
  shipping full snapshots instead of deltas);
* **per-root scoping** — a snapshot for root A must never remove, steal or
  otherwise touch anything belonging to root B. A scoping bug here silently
  deletes the catalogue.

Timestamps are asserted exactly, never approximately: the collector's
`scanned_at` arrives in the payload and the server's own "now" is injected as
`clock`, so no test ever has to compare against a fuzzy `timezone.now()`.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime, timedelta

import pytest
from django.db import connection
from django.db.utils import DataError
from django.test.utils import CaptureQueriesContext

from ilifu_catalog.software.ingest import (
    Clock,
    EmptySnapshotError,
    IngestReport,
    ManPageRenderFailure,
    SnapshotScopeError,
    UnresolvedManPageError,
    apply_snapshot,
    package_slug,
)
from ilifu_catalog.software.manpages import ManpageRenderResult
from ilifu_catalog.software.models import (
    UNCATEGORISED_DOMAIN_SLUG,
    Binary,
    CategoryRule,
    CategoryRuleType,
    ChangeEvent,
    ChangeEventKind,
    Domain,
    EnvVar,
    Library,
    ManPage,
    Package,
    ScanRoot,
    ScanRootStatus,
    SoftwareKind,
    Version,
)
from ilifu_contracts.snapshot import (
    BinaryPayload,
    LibraryPayload,
    ManPagePayload,
    PackagePayload,
    SnapshotOpen,
    VersionPayload,
)

pytestmark = pytest.mark.django_db

MODULE_ROOT = '/software/modules'
OTHER_MODULE_ROOT = '/software/legacy-modules'
CONTAINER_ROOT = '/software/containers'

SCANNED_AT = datetime(2026, 7, 28, 9, 0, tzinfo=UTC)
RESCANNED_AT = datetime(2026, 7, 29, 9, 0, tzinfo=UTC)
SERVER_NOW = datetime(2026, 7, 29, 9, 5, 30, tzinfo=UTC)

ROFF = '.TH SAMTOOLS 1\n.SH NAME\nsamtools \\- alignment tools\n'
OTHER_ROFF = '.TH BCFTOOLS 1\n.SH NAME\nbcftools \\- variant tools\n'

SAMTOOLS_MAN = ManPagePayload(name='samtools', section=1, roff=ROFF)
BCFTOOLS_MAN = ManPagePayload(name='bcftools', section=1, roff=OTHER_ROFF)
SAMTOOLS_BIN = BinaryPayload(name='samtools', path='/software/samtools/1.19/bin/samtools')


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------


def _fixed_clock(moment: datetime = SERVER_NOW) -> Clock:
    return lambda: moment


class _FakeRenderer:
    """A stand-in for `manpages.render_manpage` that records every call.

    Injecting this is what makes "an identical snapshot re-renders nothing"
    an assertion rather than a hope, and what lets a single page fail on
    demand without needing a roff source that genuinely breaks mandoc.
    """

    def __init__(self, failing_sources: Iterable[str] = ()) -> None:
        self.calls: list[str] = []
        self.failing_sources = set(failing_sources)

    def __call__(self, roff_source: str) -> ManpageRenderResult:
        self.calls.append(roff_source)
        if roff_source in self.failing_sources:
            return ManpageRenderResult(html=None, error='mandoc exited with status 1: bad roff')
        return ManpageRenderResult(html=f'<h1>{roff_source.strip()}</h1>', error=None)


def _scan_root(path: str = MODULE_ROOT, kind: str = SoftwareKind.MODULE) -> ScanRoot:
    return ScanRoot.objects.create(path=path, kind=kind)


def _declaration(
    root: str = MODULE_ROOT,
    kind: str = 'module',
    scanned_at: datetime = SCANNED_AT,
) -> SnapshotOpen:
    return SnapshotOpen(
        root=root,
        kind=kind,  # type: ignore[arg-type]
        scanned_at=scanned_at,
        collector_version='1.2.3',
    )


def _module_version(
    version: str = '1.19',
    *,
    name: str = 'samtools',
    binaries: Sequence[BinaryPayload] = (),
    manpages: Sequence[ManPagePayload] = (),
    libraries: Sequence[LibraryPayload] = (),
    env: dict[str, list[str]] | None = None,
    prefix: str | None = None,
    modulefile: str | None = None,
) -> VersionPayload:
    return VersionPayload(
        version=version,
        prefix=prefix if prefix is not None else f'/software/{name}/{version}',
        modulefile=modulefile if modulefile is not None else f'{MODULE_ROOT}/{name}/{version}.lua',
        env=env if env is not None else {},
        binaries=list(binaries),
        manpages=list(manpages),
        libraries=list(libraries),
    )


def _container_version(
    version: str = '3.5',
    *,
    name: str = 'casa',
    digest: str = 'sha256:aaaa',
    binaries: Sequence[BinaryPayload] = (),
    manpages: Sequence[ManPagePayload] = (),
    env: dict[str, list[str]] | None = None,
    deffile: str | None = None,
) -> VersionPayload:
    return VersionPayload(
        version=version,
        image_path=f'{CONTAINER_ROOT}/{name}-{version}.sif',
        image_digest=digest,
        env=env if env is not None else {},
        binaries=list(binaries),
        manpages=list(manpages),
        deffile=deffile,
    )


def _package(
    name: str = 'samtools',
    versions: Sequence[VersionPayload] | None = None,
    blurb: str | None = 'Tools for alignment data.',
) -> PackagePayload:
    return PackagePayload(
        name=name,
        blurb=blurb,
        versions=list(versions) if versions is not None else [_module_version(name=name)],
    )


def _documented_package(*pages: ManPagePayload) -> list[PackagePayload]:
    """A one-package, one-version snapshot carrying exactly `pages`."""
    return [_package(versions=[_module_version(manpages=list(pages))])]


def _apply(
    scan_root: ScanRoot,
    packages: Sequence[PackagePayload],
    *,
    declaration: SnapshotOpen | None = None,
    render: _FakeRenderer | None = None,
    clock: Clock | None = None,
) -> IngestReport:
    return apply_snapshot(
        scan_root=scan_root,
        declaration=declaration
        if declaration is not None
        else _declaration(root=scan_root.path, kind=scan_root.kind),
        packages=packages,
        clock=clock if clock is not None else _fixed_clock(),
        render=render if render is not None else _FakeRenderer(),
    )


# --------------------------------------------------------------------------
# empty snapshot / first population
# --------------------------------------------------------------------------


def test_should_lock_the_scan_root_row_for_update_when_applying_a_snapshot() -> None:
    """Two applies for one root must serialise on the root's row lock.

    Celery is at-least-once, so a worker restart or a redelivered task can
    run two applies for one root concurrently — both create the same package
    slug and one dies on the unique constraint, or one's removal pass
    deletes versions the other just wrote. Asserted via the captured SQL
    rather than two racing threads: a threaded `transaction=True` test is
    exactly the CI flake the original TODO refused to ship, and `FOR
    UPDATE` on the root row *is* the behaviour — Postgres serialises the
    second transaction on it until the first commits.
    """
    with CaptureQueriesContext(connection) as captured:
        _apply(_scan_root(), [_package()])

    locking_queries = [
        query['sql']
        for query in captured.captured_queries
        if 'FOR UPDATE' in query['sql'] and 'scanroot' in query['sql'].lower()
    ]
    assert locking_queries, 'apply_snapshot took no FOR UPDATE lock on the scan root row'


def test_should_report_no_changes_when_an_empty_snapshot_meets_an_empty_database() -> None:
    report = _apply(_scan_root(), [])

    assert (report.added, report.updated, report.removed) == (0, 0, 0)
    assert report.render_failures == ()
    assert Package.objects.count() == 0
    assert ChangeEvent.objects.count() == 0


def test_should_create_the_whole_tree_when_first_populating_a_root() -> None:
    scan_root = _scan_root()
    payload = _package(
        versions=[
            _module_version(
                '1.19',
                binaries=[SAMTOOLS_BIN],
                manpages=[SAMTOOLS_MAN],
                env={'PATH': ['/software/samtools/1.19/bin']},
            )
        ]
    )

    report = _apply(scan_root, [payload])

    package = Package.objects.get()
    version = Version.objects.get()
    assert package.name == 'samtools'
    assert package.slug == package_slug('samtools', SoftwareKind.MODULE)
    assert package.source == SoftwareKind.MODULE
    assert package.blurb == 'Tools for alignment data.'
    assert version.package == package
    assert version.scan_root == scan_root
    assert version.record_type == SoftwareKind.MODULE
    assert version.prefix == '/software/samtools/1.19'
    assert version.modulefile == f'{MODULE_ROOT}/samtools/1.19.lua'
    assert version.image_path == ''
    assert version.image_digest == ''
    assert version.last_scanned == SCANNED_AT
    assert version.digest_changed_at is None
    assert Binary.objects.get().path == '/software/samtools/1.19/bin/samtools'
    assert ManPage.objects.get().rendered_html == f'<h1>{ROFF.strip()}</h1>'
    assert EnvVar.objects.get().key == 'PATH'
    # one event for the package, one for its version
    assert (report.added, report.updated, report.removed) == (2, 0, 0)


def test_should_derive_distinct_slugs_when_a_name_exists_as_both_module_and_container() -> None:
    assert package_slug('samtools', SoftwareKind.MODULE) != package_slug(
        'samtools', SoftwareKind.CONTAINER
    )


@pytest.mark.parametrize(
    ('first_name', 'second_name'),
    [
        ('py-numpy', 'Py-NumPy'),  # case differs, slugify lowercases
        ('g++', 'g'),  # slugify drops '+', leaving the bare stem
        ('open mpi', 'open-mpi'),  # slugify turns whitespace into '-'
        ('++', '--'),  # slugify strips both to the empty string
    ],
)
def test_should_derive_distinct_slugs_when_two_names_slugify_the_same(
    first_name: str, second_name: str
) -> None:
    assert package_slug(first_name, SoftwareKind.MODULE) != package_slug(
        second_name, SoftwareKind.MODULE
    )


def test_should_keep_the_bare_name_in_the_slug_when_the_name_is_already_slug_shaped() -> None:
    assert package_slug('samtools', SoftwareKind.MODULE) == 'samtools-module'


def test_should_fit_the_slug_field_when_the_package_name_is_at_its_maximum_length() -> None:
    slug_field_max_length = Package._meta.get_field('slug').max_length
    name_field_max_length = Package._meta.get_field('name').max_length
    assert slug_field_max_length is not None
    assert name_field_max_length is not None

    for name in ('n' * name_field_max_length, 'N' * name_field_max_length):
        assert len(package_slug(name, SoftwareKind.CONTAINER)) <= slug_field_max_length


def test_should_ingest_both_packages_when_two_names_slugify_the_same() -> None:
    scan_root = _scan_root()

    report = _apply(
        scan_root,
        [
            _package('py-numpy', [_module_version(name='py-numpy')]),
            _package('Py-NumPy', [_module_version(name='Py-NumPy')]),
        ],
    )

    assert set(Package.objects.values_list('name', flat=True)) == {'py-numpy', 'Py-NumPy'}
    assert (report.added, report.updated, report.removed) == (4, 0, 0)


def test_should_record_change_events_against_the_scan_root_that_produced_them() -> None:
    scan_root = _scan_root()

    _apply(scan_root, [_package()])

    events = list(ChangeEvent.objects.order_by('id'))
    assert [event.kind for event in events] == [ChangeEventKind.ADDED, ChangeEventKind.ADDED]
    assert {event.scan_root_id for event in events} == {scan_root.pk}
    assert [event.target_description for event in events] == ['samtools', 'samtools/1.19']


def test_should_stamp_the_scan_root_with_the_scan_time_and_item_count() -> None:
    scan_root = _scan_root()
    scan_root.status = ScanRootStatus.QUEUED
    scan_root.save(update_fields=['status'])

    _apply(
        scan_root,
        [_package(versions=[_module_version('1.19'), _module_version('1.20')])],
    )

    scan_root.refresh_from_db()
    assert scan_root.last_scanned == SCANNED_AT
    assert scan_root.item_count == 2
    assert scan_root.status == ScanRootStatus.HEALTHY


# --------------------------------------------------------------------------
# categorisation
# --------------------------------------------------------------------------


def test_should_assign_the_matching_domain_when_a_category_rule_matches_a_new_package() -> None:
    bioinformatics = Domain.objects.get(slug='bioinformatics')
    CategoryRule.objects.create(
        pattern='alignment', rule_type=CategoryRuleType.KEYWORD, domain=bioinformatics, priority=10
    )

    _apply(_scan_root(), [_package()])

    assert Package.objects.get().domain == bioinformatics


def test_should_fall_back_to_uncategorised_when_no_category_rule_matches() -> None:
    # NOTE: name overridden from the `samtools` default — `0005_seed_starting_category_rules`
    # (see software/migrations) seeds a real `samtools` -> Bioinformatics rule into every test
    # database, so the default name would now match and this "nothing matches" case needs an
    # explicitly unmatched name instead.
    _apply(_scan_root(), [_package(name='an-unmatched-tool', blurb=None)])

    assert Package.objects.get().domain.slug == UNCATEGORISED_DOMAIN_SLUG
    assert Package.objects.get().blurb == ''


def test_should_leave_an_existing_packages_domain_alone_when_a_rule_would_now_match() -> None:
    scan_root = _scan_root()
    _apply(scan_root, [_package()])
    package = Package.objects.get()
    radio = Domain.objects.get(slug='radio-astronomy')
    package.domain = radio
    package.save(update_fields=['domain'])
    CategoryRule.objects.create(
        pattern='alignment',
        rule_type=CategoryRuleType.KEYWORD,
        domain=Domain.objects.get(slug='bioinformatics'),
        priority=10,
    )

    _apply(scan_root, [_package()])

    assert Package.objects.get().domain == radio


# --------------------------------------------------------------------------
# idempotency
# --------------------------------------------------------------------------


def test_should_report_no_changes_when_the_same_snapshot_is_applied_twice() -> None:
    scan_root = _scan_root()
    payload = _package(
        versions=[
            _module_version(
                binaries=[SAMTOOLS_BIN],
                manpages=[SAMTOOLS_MAN],
                env={
                    'PATH': ['/software/samtools/1.19/bin'],
                    'SAMTOOLS_HOME': ['/software/samtools'],
                },
            )
        ]
    )
    _apply(scan_root, [payload])
    events_after_first = ChangeEvent.objects.count()

    report = _apply(scan_root, [payload])

    assert (report.added, report.updated, report.removed) == (0, 0, 0)
    assert ChangeEvent.objects.count() == events_after_first
    assert Package.objects.count() == 1
    assert Version.objects.count() == 1
    assert Binary.objects.count() == 1
    assert ManPage.objects.count() == 1
    assert EnvVar.objects.count() == 2


def test_should_not_rerender_man_pages_when_the_same_snapshot_is_applied_twice() -> None:
    scan_root = _scan_root()
    payload = _documented_package(SAMTOOLS_MAN)
    _apply(scan_root, payload)
    renderer = _FakeRenderer()

    _apply(scan_root, payload, render=renderer)

    assert renderer.calls == []


def test_should_restamp_last_scanned_on_unchanged_versions_when_reapplying() -> None:
    scan_root = _scan_root()
    _apply(scan_root, [_package()])

    report = _apply(
        scan_root,
        [_package()],
        declaration=_declaration(scanned_at=RESCANNED_AT),
    )

    assert (report.added, report.updated, report.removed) == (0, 0, 0)
    assert Version.objects.get().last_scanned == RESCANNED_AT


# --------------------------------------------------------------------------
# additions, updates, removals
# --------------------------------------------------------------------------


def test_should_add_a_version_when_the_snapshot_gained_one() -> None:
    scan_root = _scan_root()
    _apply(scan_root, [_package(versions=[_module_version('1.19')])])

    report = _apply(
        scan_root, [_package(versions=[_module_version('1.19'), _module_version('1.20')])]
    )

    assert (report.added, report.updated, report.removed) == (1, 0, 0)
    assert set(Version.objects.values_list('version', flat=True)) == {'1.19', '1.20'}
    assert (
        ChangeEvent.objects.filter(kind=ChangeEventKind.ADDED).latest('id').target_description
        == 'samtools/1.20'
    )


def test_should_remove_a_version_when_the_snapshot_dropped_one() -> None:
    scan_root = _scan_root()
    _apply(scan_root, [_package(versions=[_module_version('1.19'), _module_version('1.20')])])

    report = _apply(scan_root, [_package(versions=[_module_version('1.19')])])

    assert (report.added, report.updated, report.removed) == (0, 0, 1)
    assert list(Version.objects.values_list('version', flat=True)) == ['1.19']
    assert Package.objects.count() == 1
    removed = ChangeEvent.objects.get(kind=ChangeEventKind.REMOVED)
    assert removed.target_description == 'samtools/1.20'


def test_should_remove_the_package_when_every_one_of_its_versions_disappeared() -> None:
    # A survivor rides along so this is a package disappearing rather than the
    # root emptying — `_refuse_a_total_wipe` refuses the latter, and without
    # the survivor this would be testing that guard instead of this removal.
    scan_root = _scan_root()
    survivor = _package('bcftools', [_module_version(name='bcftools')])
    _apply(scan_root, [_package(), survivor])

    report = _apply(scan_root, [survivor])

    assert (report.added, report.updated, report.removed) == (0, 0, 2)
    assert list(Package.objects.values_list('name', flat=True)) == ['bcftools']
    assert Version.objects.count() == 1
    assert [
        event.target_description
        for event in ChangeEvent.objects.filter(kind=ChangeEventKind.REMOVED).order_by('id')
    ] == ['samtools/1.19', 'samtools']


def test_should_update_the_blurb_when_it_changed() -> None:
    scan_root = _scan_root()
    _apply(scan_root, [_package()])

    report = _apply(scan_root, [_package(blurb='Now with more alignment.')])

    assert (report.added, report.updated, report.removed) == (0, 1, 0)
    assert Package.objects.get().blurb == 'Now with more alignment.'
    assert ChangeEvent.objects.get(kind=ChangeEventKind.UPDATED).target_description == (
        'samtools: blurb'
    )


def test_should_keep_the_first_blurb_when_one_snapshot_names_a_package_twice() -> None:
    scan_root = _scan_root()
    duplicated = [
        _package(versions=[_module_version('1.19')], blurb='first'),
        _package(versions=[_module_version('1.20')], blurb='second'),
    ]

    _apply(scan_root, duplicated)
    report = _apply(scan_root, duplicated)

    assert Package.objects.get().blurb == 'first'
    assert (report.added, report.updated, report.removed) == (0, 0, 0)


def test_should_update_the_path_fields_when_the_modulefile_moved() -> None:
    scan_root = _scan_root()
    _apply(scan_root, [_package()])

    report = _apply(
        scan_root,
        [_package(versions=[_module_version(modulefile='/software/modules/moved/1.19.lua')])],
    )

    assert (report.added, report.updated, report.removed) == (0, 1, 0)
    assert Version.objects.get().modulefile == '/software/modules/moved/1.19.lua'
    assert 'paths' in ChangeEvent.objects.get(kind=ChangeEventKind.UPDATED).target_description


def test_should_replace_the_binary_set_when_it_changed() -> None:
    scan_root = _scan_root()
    _apply(
        scan_root,
        [
            _package(
                versions=[_module_version(binaries=[BinaryPayload(name='samtools', path='/a')])]
            )
        ],
    )

    report = _apply(
        scan_root,
        [
            _package(
                versions=[
                    _module_version(
                        binaries=[
                            BinaryPayload(name='samtools', path='/a'),
                            BinaryPayload(name='bgzip', path='/b'),
                        ]
                    )
                ]
            )
        ],
    )

    assert (report.added, report.updated, report.removed) == (0, 1, 0)
    assert set(Binary.objects.values_list('name', flat=True)) == {'samtools', 'bgzip'}
    assert 'binaries' in ChangeEvent.objects.get(kind=ChangeEventKind.UPDATED).target_description


def test_should_flag_a_binary_as_documented_when_a_man_page_shares_its_name() -> None:
    _apply(
        _scan_root(),
        [
            _package(
                versions=[
                    _module_version(
                        binaries=[
                            BinaryPayload(name='samtools', path='/a'),
                            BinaryPayload(name='bgzip', path='/b'),
                        ],
                        manpages=[SAMTOOLS_MAN],
                    )
                ]
            )
        ],
    )

    assert Binary.objects.get(name='samtools').has_man is True
    assert Binary.objects.get(name='bgzip').has_man is False


def test_should_add_a_man_page_when_the_snapshot_gained_one() -> None:
    scan_root = _scan_root()
    _apply(scan_root, _documented_package(SAMTOOLS_MAN))

    report = _apply(scan_root, _documented_package(SAMTOOLS_MAN, BCFTOOLS_MAN))

    assert (report.added, report.updated, report.removed) == (0, 1, 0)
    assert set(ManPage.objects.values_list('name', flat=True)) == {'samtools', 'bcftools'}


def test_should_remove_a_man_page_when_the_snapshot_dropped_one() -> None:
    scan_root = _scan_root()
    _apply(scan_root, _documented_package(SAMTOOLS_MAN, BCFTOOLS_MAN))

    report = _apply(scan_root, _documented_package(SAMTOOLS_MAN))

    assert (report.added, report.updated, report.removed) == (0, 1, 0)
    assert list(ManPage.objects.values_list('name', flat=True)) == ['samtools']
    assert 'man pages' in ChangeEvent.objects.get(kind=ChangeEventKind.UPDATED).target_description


# --------------------------------------------------------------------------
# libraries
# --------------------------------------------------------------------------


NUMPY_LIB = LibraryPayload(ecosystem='python', name='numpy', version='2.1.0')
PANDAS_LIB = LibraryPayload(ecosystem='python', name='pandas', version='2.2.3')


def _package_with_libraries(*libraries: LibraryPayload) -> list[PackagePayload]:
    return [_package(versions=[_module_version(libraries=list(libraries))])]


def test_should_store_a_versions_libraries_when_first_ingested() -> None:
    # Two added events: the package, and its one version. The libraries ride
    # along inside the version rather than being change events of their own.
    report = _apply(_scan_root(), _package_with_libraries(NUMPY_LIB, PANDAS_LIB))

    assert report.added == 2
    assert list(
        Library.objects.order_by('name').values_list('ecosystem', 'name', 'library_version')
    ) == [('python', 'numpy', '2.1.0'), ('python', 'pandas', '2.2.3')]


def test_should_write_no_change_event_when_the_same_libraries_are_ingested_twice() -> None:
    scan_root = _scan_root()
    _apply(scan_root, _package_with_libraries(NUMPY_LIB, PANDAS_LIB))
    ChangeEvent.objects.all().delete()

    report = _apply(scan_root, _package_with_libraries(NUMPY_LIB, PANDAS_LIB))

    assert (report.added, report.updated, report.removed) == (0, 0, 0)
    assert ChangeEvent.objects.count() == 0


def test_should_write_no_change_event_when_only_the_library_order_differs() -> None:
    """The comparison must not depend on the order the collector walked in.

    The collector sorts, but `os.scandir` order is not a promise and the sort
    is one refactor away from being lost. If this compared lists, every
    version carrying libraries would report "updated ... libraries" on every
    scan — thousands of change events describing nothing, on a screen whose
    whole job is showing what changed.
    """
    scan_root = _scan_root()
    _apply(scan_root, _package_with_libraries(NUMPY_LIB, PANDAS_LIB))
    ChangeEvent.objects.all().delete()

    report = _apply(scan_root, _package_with_libraries(PANDAS_LIB, NUMPY_LIB))

    assert (report.added, report.updated, report.removed) == (0, 0, 0)
    assert ChangeEvent.objects.count() == 0


def test_should_record_an_update_when_a_library_was_upgraded() -> None:
    scan_root = _scan_root()
    _apply(scan_root, _package_with_libraries(NUMPY_LIB))
    ChangeEvent.objects.all().delete()

    report = _apply(
        scan_root,
        _package_with_libraries(LibraryPayload(ecosystem='python', name='numpy', version='2.2.6')),
    )

    assert report.updated == 1
    assert 'libraries' in ChangeEvent.objects.get(kind=ChangeEventKind.UPDATED).target_description
    assert Library.objects.get().library_version == '2.2.6'


def test_should_remove_a_library_that_is_no_longer_installed() -> None:
    scan_root = _scan_root()
    _apply(scan_root, _package_with_libraries(NUMPY_LIB, PANDAS_LIB))
    ChangeEvent.objects.all().delete()

    report = _apply(scan_root, _package_with_libraries(NUMPY_LIB))

    assert report.updated == 1
    assert list(Library.objects.values_list('name', flat=True)) == ['numpy']


def test_should_leave_a_container_version_alone_when_it_carries_no_libraries() -> None:
    # Container roots are not scanned for libraries yet, so every container
    # version compares empty-to-empty. That must be a no-op, not an update.
    scan_root = _scan_root(CONTAINER_ROOT, SoftwareKind.CONTAINER)
    declaration = _declaration(root=CONTAINER_ROOT, kind='container')
    packages = [_package(name='casa', versions=[_container_version()])]
    _apply(scan_root, packages, declaration=declaration)
    ChangeEvent.objects.all().delete()

    report = _apply(scan_root, packages, declaration=declaration)

    assert (report.added, report.updated, report.removed) == (0, 0, 0)
    assert Library.objects.count() == 0


def test_should_batch_library_writes_rather_than_scale_queries_with_library_count() -> None:
    """179 R libraries must not cost 179 times one.

    This is the largest inventory any version carries — bigger than its
    binaries — and a real root has thousands of them across its versions.
    """
    scan_root = _scan_root()
    many = [
        LibraryPayload(ecosystem='python', name=f'lib{index:03d}', version='1.0')
        for index in range(50)
    ]

    with CaptureQueriesContext(connection) as captured:
        _apply(scan_root, _package_with_libraries(*many))

    assert Library.objects.count() == 50
    assert len(captured) < 40


def test_should_refuse_a_man_page_that_still_references_its_roff_by_digest() -> None:
    """The diff engine only ever sees resolved roff, and says so if it does not.

    A page may name its roff by SHA-256 on the wire so one copy can be shared
    by every version shipping an identical page; `snapshots.resolve_manpage_blobs`
    expands that before anything is staged. Failing loudly here matters because
    the alternative is silent and permanent: an unresolved page would store an
    empty `roff_source`, render to an empty page, and then compare *equal* on
    every later scan — so the emptiness would never heal.
    """
    unresolved = ManPagePayload(
        name='samtools', section=1, roff_sha256=hashlib.sha256(b'.TH SAMTOOLS 1').hexdigest()
    )

    with pytest.raises(UnresolvedManPageError, match='must be resolved before staging'):
        _apply(_scan_root(), _documented_package(unresolved))


def test_should_batch_man_page_writes_rather_than_scale_queries_with_page_count() -> None:
    """Ingesting twenty pages must not cost twenty times ingesting one.

    Not a round-trip micro-optimisation. Every write to `software_manpage`
    fires the trigger that rebuilds `Package.search_vector` by re-aggregating
    the text of every man page of every version of the package (0004
    migration), so a write per page made indexing a package quadratic in its
    own documentation — on the hottest path in the system. This pins the
    batching that keeps it linear; the statement-level trigger is the other
    half, and only both together are worth anything.
    """
    pages = [
        ManPagePayload(name=f'tool{index}', section=1, roff=f'.TH TOOL{index} 1\n')
        for index in range(20)
    ]

    def _snapshot(name: str, *carried: ManPagePayload) -> list[PackagePayload]:
        # Distinct package names per root: `(package, version)` is unique
        # catalogue-wide, so reusing one name would have the second root's
        # version refused outright and this test would measure nothing.
        return [_package(name=name, versions=[_module_version(name=name, manpages=list(carried))])]

    with CaptureQueriesContext(connection) as single:
        _apply(_scan_root(path='/software/one'), _snapshot('one-page-tool', pages[0]))
    with CaptureQueriesContext(connection) as twenty:
        _apply(_scan_root(path='/software/many'), _snapshot('many-page-tool', *pages))

    # Twenty times the pages, and the query count barely moves — the
    # difference is bounded by the handful of statements the batch itself
    # needs, not by the number of pages in it.
    assert len(twenty) <= len(single) + 2


def test_should_rerender_a_man_page_when_its_roff_source_changed() -> None:
    scan_root = _scan_root()
    _apply(scan_root, _documented_package(SAMTOOLS_MAN))
    renderer = _FakeRenderer()
    revised_roff = ROFF + '.SH OPTIONS\n'

    report = _apply(
        scan_root,
        _documented_package(ManPagePayload(name='samtools', section=1, roff=revised_roff)),
        render=renderer,
    )

    assert renderer.calls == [revised_roff]
    assert (report.added, report.updated, report.removed) == (0, 1, 0)
    manpage = ManPage.objects.get()
    assert manpage.roff_source == revised_roff
    assert manpage.rendered_html == f'<h1>{revised_roff.strip()}</h1>'


def test_should_replace_env_vars_when_they_changed() -> None:
    scan_root = _scan_root()
    _apply(scan_root, [_package(versions=[_module_version(env={'PATH': ['/a']})])])

    report = _apply(scan_root, [_package(versions=[_module_version(env={'PATH': ['/a', '/b']})])])

    assert (report.added, report.updated, report.removed) == (0, 1, 0)
    assert list(EnvVar.objects.order_by('position').values_list('position', 'value')) == [
        (0, '/a'),
        (1, '/b'),
    ]
    assert 'environment' in ChangeEvent.objects.get(kind=ChangeEventKind.UPDATED).target_description


# --------------------------------------------------------------------------
# containers and digests
# --------------------------------------------------------------------------


def test_should_leave_digest_changed_at_unset_when_a_container_version_is_first_seen() -> None:
    scan_root = _scan_root(CONTAINER_ROOT, SoftwareKind.CONTAINER)

    _apply(scan_root, [_package('casa', [_container_version()], blurb=None)])

    version = Version.objects.get()
    assert version.record_type == SoftwareKind.CONTAINER
    assert version.image_digest == 'sha256:aaaa'
    assert version.digest_changed_at is None


def test_should_record_when_the_container_digest_changed() -> None:
    scan_root = _scan_root(CONTAINER_ROOT, SoftwareKind.CONTAINER)
    _apply(scan_root, [_package('casa', [_container_version()], blurb=None)])

    report = _apply(
        scan_root,
        [_package('casa', [_container_version(digest='sha256:bbbb')], blurb=None)],
        clock=_fixed_clock(SERVER_NOW),
    )

    version = Version.objects.get()
    assert version.image_digest == 'sha256:bbbb'
    assert version.digest_changed_at == SERVER_NOW
    assert (report.added, report.updated, report.removed) == (0, 1, 0)
    assert (
        'image digest' in ChangeEvent.objects.get(kind=ChangeEventKind.UPDATED).target_description
    )


def test_should_leave_digest_changed_at_unset_when_the_container_digest_is_unchanged() -> None:
    scan_root = _scan_root(CONTAINER_ROOT, SoftwareKind.CONTAINER)
    _apply(scan_root, [_package('casa', [_container_version()], blurb=None)])

    report = _apply(scan_root, [_package('casa', [_container_version()], blurb=None)])

    assert Version.objects.get().digest_changed_at is None
    assert (report.added, report.updated, report.removed) == (0, 0, 0)


# --------------------------------------------------------------------------
# the definition file: create, diff, never erase
# --------------------------------------------------------------------------


def test_should_store_the_definition_file_when_a_container_version_is_created() -> None:
    scan_root = _scan_root(CONTAINER_ROOT, SoftwareKind.CONTAINER)
    deffile = 'Bootstrap: docker\nFrom: ubuntu:22.04'

    _apply(scan_root, [_package('casa', [_container_version(deffile=deffile)], blurb=None)])

    assert Version.objects.get().deffile == deffile


def test_should_store_null_when_a_created_version_reports_no_definition_file() -> None:
    scan_root = _scan_root(CONTAINER_ROOT, SoftwareKind.CONTAINER)

    _apply(scan_root, [_package('casa', [_container_version()], blurb=None)])

    assert Version.objects.get().deffile is None


def test_should_store_an_empty_definition_file_when_the_image_records_none() -> None:
    """'' is the collector's finding "inspected, the image records none" —
    it must reach the row as '', not collapse into NULL's "never collected"."""
    scan_root = _scan_root(CONTAINER_ROOT, SoftwareKind.CONTAINER)

    _apply(scan_root, [_package('casa', [_container_version(deffile='')], blurb=None)])

    version = Version.objects.get()
    assert version.deffile is not None
    assert version.deffile == ''


def test_should_record_a_change_when_the_definition_file_changes() -> None:
    scan_root = _scan_root(CONTAINER_ROOT, SoftwareKind.CONTAINER)
    _apply(
        scan_root, [_package('casa', [_container_version(deffile='Bootstrap: docker')], blurb=None)]
    )

    report = _apply(
        scan_root,
        [
            _package(
                'casa',
                [_container_version(deffile='Bootstrap: docker\nFrom: ubuntu:24.04')],
                blurb=None,
            )
        ],
    )

    assert Version.objects.get().deffile == 'Bootstrap: docker\nFrom: ubuntu:24.04'
    assert (report.added, report.updated, report.removed) == (0, 1, 0)
    assert (
        'definition file'
        in ChangeEvent.objects.get(kind=ChangeEventKind.UPDATED).target_description
    )


def test_should_keep_the_stored_definition_file_when_a_scan_does_not_report_one() -> None:
    """None on the wire is "not collected", never "there is none".

    An older collector, or a scan whose inspect failed, sends None — and
    erasing a stored def file on that would lose it on the first bad night
    and never recover it: the image's digest is unchanged, so no later scan
    re-reads it.
    """
    scan_root = _scan_root(CONTAINER_ROOT, SoftwareKind.CONTAINER)
    _apply(
        scan_root, [_package('casa', [_container_version(deffile='Bootstrap: docker')], blurb=None)]
    )

    report = _apply(scan_root, [_package('casa', [_container_version(deffile=None)], blurb=None)])

    assert Version.objects.get().deffile == 'Bootstrap: docker'
    assert (report.added, report.updated, report.removed) == (0, 0, 0)


def test_should_clear_the_definition_file_when_the_image_is_rebuilt_and_its_inspect_fails() -> None:
    """The keep-on-None rule is justified by "the digest is unchanged, so no
    later scan re-reads it" — which does not hold when the digest changes in
    the same update. A rebuilt image (new digest) whose own inspect failed
    must not go on showing the replaced image's recipe as its provenance.
    """
    scan_root = _scan_root(CONTAINER_ROOT, SoftwareKind.CONTAINER)
    _apply(
        scan_root, [_package('casa', [_container_version(deffile='Bootstrap: docker')], blurb=None)]
    )

    report = _apply(
        scan_root,
        [_package('casa', [_container_version(digest='sha256:bbbb', deffile=None)], blurb=None)],
    )

    version = Version.objects.get()
    assert version.image_digest == 'sha256:bbbb'
    assert version.deffile is None
    assert (report.added, report.updated, report.removed) == (0, 1, 0)
    assert (
        'definition file'
        in ChangeEvent.objects.get(kind=ChangeEventKind.UPDATED).target_description
    )


def test_should_not_report_a_change_when_the_definition_file_is_unchanged() -> None:
    scan_root = _scan_root(CONTAINER_ROOT, SoftwareKind.CONTAINER)
    _apply(
        scan_root, [_package('casa', [_container_version(deffile='Bootstrap: docker')], blurb=None)]
    )

    report = _apply(
        scan_root, [_package('casa', [_container_version(deffile='Bootstrap: docker')], blurb=None)]
    )

    assert (report.added, report.updated, report.removed) == (0, 0, 0)


def test_should_clear_the_definition_file_when_the_image_stops_recording_one() -> None:
    """A rebuilt image genuinely without a def file must be allowed to say
    so: '' is a collected fact, and it overwrites — unlike None."""
    scan_root = _scan_root(CONTAINER_ROOT, SoftwareKind.CONTAINER)
    _apply(
        scan_root, [_package('casa', [_container_version(deffile='Bootstrap: docker')], blurb=None)]
    )

    report = _apply(scan_root, [_package('casa', [_container_version(deffile='')], blurb=None)])

    version = Version.objects.get()
    assert version.deffile == ''
    assert version.deffile is not None
    assert (report.added, report.updated, report.removed) == (0, 1, 0)
    assert (
        'definition file'
        in ChangeEvent.objects.get(kind=ChangeEventKind.UPDATED).target_description
    )


# --------------------------------------------------------------------------
# per-root scoping — the most dangerous class of bug in the system
# --------------------------------------------------------------------------


def test_should_not_remove_versions_belonging_to_another_root() -> None:
    # Root A drops 1.19 and keeps 1.21 rather than emptying: the scoping this
    # asserts is about which root a removal reaches, and an empty snapshot
    # would be refused before the removal pass ran at all.
    root_a = _scan_root(MODULE_ROOT)
    root_b = _scan_root(OTHER_MODULE_ROOT)
    _apply(root_a, [_package(versions=[_module_version('1.19'), _module_version('1.21')])])
    _apply(root_b, [_package(versions=[_module_version('1.20')])])

    report = _apply(root_a, [_package(versions=[_module_version('1.21')])])

    assert (report.added, report.updated, report.removed) == (0, 0, 1)
    assert sorted(Version.objects.values_list('version', flat=True)) == ['1.20', '1.21']
    assert Version.objects.get(version='1.20').scan_root == root_b
    assert Package.objects.count() == 1


def test_should_not_remove_packages_belonging_to_another_root() -> None:
    # `samtools` goes, `bwa` stays, so root A is not emptied — an empty
    # snapshot is refused before the removal pass, and the point here is that
    # deleting an emptied *package* never reaches root B's.
    root_a = _scan_root(MODULE_ROOT)
    root_b = _scan_root(OTHER_MODULE_ROOT)
    survivor = _package('bwa', [_module_version(name='bwa')])
    _apply(root_a, [_package('samtools'), survivor])
    _apply(root_b, [_package('bcftools', [_module_version(name='bcftools')])])

    _apply(root_a, [survivor])

    assert sorted(Package.objects.values_list('name', flat=True)) == ['bcftools', 'bwa']
    assert Version.objects.get(package__name='bcftools').scan_root == root_b


def test_should_not_steal_a_version_already_owned_by_another_root(
    caplog: pytest.LogCaptureFixture,
) -> None:
    root_a = _scan_root(MODULE_ROOT)
    root_b = _scan_root(OTHER_MODULE_ROOT)
    _apply(root_a, [_package(versions=[_module_version('1.19')])])

    with caplog.at_level(logging.WARNING):
        report = _apply(root_b, [_package(versions=[_module_version('1.19')])])

    assert (report.added, report.updated, report.removed) == (0, 0, 0)
    assert Version.objects.get().scan_root == root_a
    assert 'samtools/1.19' in caplog.text


def test_should_not_rewrite_a_shared_packages_blurb_when_another_root_also_provides_it() -> None:
    """Two roots providing one package must not take turns rewriting its blurb.

    `Package` is catalogue-wide but its blurb comes from one root's
    modulefile, so a root that overwrote a blurb another root had just
    written would leave the two scans flipping it back and forth forever —
    an `updated` event on every scan, in perpetuity, for a catalogue that is
    not actually changing.
    """
    root_a = _scan_root(MODULE_ROOT)
    root_b = _scan_root(OTHER_MODULE_ROOT)
    from_a = [_package(versions=[_module_version('1.19')], blurb='described by root A')]
    from_b = [_package(versions=[_module_version('1.20')], blurb='described by root B')]

    _apply(root_a, from_a)
    _apply(root_b, from_b)

    assert Package.objects.get().blurb == 'described by root A'
    assert (_apply(root_a, from_a).updated, _apply(root_b, from_b).updated) == (0, 0)


def test_should_reject_a_snapshot_whose_declared_root_is_not_the_scan_root() -> None:
    scan_root = _scan_root(MODULE_ROOT)

    with pytest.raises(SnapshotScopeError, match='declared root'):
        _apply(scan_root, [], declaration=_declaration(root=OTHER_MODULE_ROOT))


def test_should_reject_a_snapshot_whose_declared_kind_is_not_the_scan_roots_kind() -> None:
    scan_root = _scan_root(MODULE_ROOT)

    with pytest.raises(SnapshotScopeError, match='declared kind'):
        _apply(scan_root, [], declaration=_declaration(root=MODULE_ROOT, kind='container'))


def test_should_reject_a_container_version_payload_on_a_module_root() -> None:
    scan_root = _scan_root(MODULE_ROOT)

    with pytest.raises(SnapshotScopeError, match='container version'):
        _apply(scan_root, [_package('casa', [_container_version()])])


def test_should_reject_a_module_version_payload_on_a_container_root() -> None:
    scan_root = _scan_root(CONTAINER_ROOT, SoftwareKind.CONTAINER)

    with pytest.raises(SnapshotScopeError, match='module version'):
        _apply(
            scan_root,
            [_package()],
            declaration=_declaration(root=CONTAINER_ROOT, kind='container'),
        )


# --------------------------------------------------------------------------
# failure handling
# --------------------------------------------------------------------------


def test_should_leave_the_database_unchanged_when_a_package_fails_part_way_through() -> None:
    scan_root = _scan_root()
    overlong_path = '/software/' + 'x' * 600

    with pytest.raises(DataError):
        _apply(
            scan_root,
            [
                _package('samtools'),
                _package(
                    'bcftools',
                    [
                        _module_version(
                            name='bcftools',
                            binaries=[BinaryPayload(name='bcftools', path=overlong_path)],
                        )
                    ],
                ),
            ],
        )

    assert Package.objects.count() == 0
    assert Version.objects.count() == 0
    assert ChangeEvent.objects.count() == 0


def test_should_continue_ingesting_when_a_single_man_page_fails_to_render() -> None:
    scan_root = _scan_root()
    renderer = _FakeRenderer(failing_sources=[OTHER_ROFF])

    report = _apply(
        scan_root,
        _documented_package(SAMTOOLS_MAN, BCFTOOLS_MAN),
        render=renderer,
    )

    assert ManPage.objects.count() == 2
    assert ManPage.objects.get(name='samtools').rendered_html == f'<h1>{ROFF.strip()}</h1>'
    assert ManPage.objects.get(name='bcftools').rendered_html == ''
    assert ManPage.objects.get(name='bcftools').roff_source == OTHER_ROFF
    assert (report.added, report.updated, report.removed) == (2, 0, 0)
    assert report.render_failures == (
        ManPageRenderFailure(
            package='samtools',
            version='1.19',
            manpage='bcftools',
            section=1,
            error='mandoc exited with status 1: bad roff',
        ),
    )


# --------------------------------------------------------------------------
# the report itself
# --------------------------------------------------------------------------


def test_should_convert_the_report_to_the_contracts_snapshot_result() -> None:
    report = IngestReport(added=3, updated=2, removed=1)

    result = report.as_snapshot_result()

    assert result.model_dump() == {'added': 3, 'updated': 2, 'removed': 1}


# --------------------------------------------------------------------------
# the total-wipe guard
# --------------------------------------------------------------------------


class TestRefusingATotalWipe:
    """A snapshot that empties a populated root is refused, not applied.

    Full-snapshot semantics are correct — the absence of a package *is* the
    instruction to remove it — but "absent" and "the collector found nothing"
    arrive as the same empty list, and only one of them is a real answer.

    The realistic cause is upstream: `lmod.py` filters spider's index on an
    exact `mpath == str(root)` comparison, so a scan root registered by a path
    that is a symlink matches no entry and yields zero packages. Every check
    downstream passes — the declaration names the right root, the batches are
    well formed — and the root's entire catalogue is deleted while the
    collector reports success.

    Refusing costs an operator who genuinely retired a root one extra step
    (disable or delete it on the admin screen, which cascades). Not refusing
    costs a silent deletion that only a rescan repairs, and only if the cause
    has been found.
    """

    def test_should_refuse_and_change_nothing_when_a_snapshot_empties_a_populated_root(
        self,
    ) -> None:
        scan_root = _scan_root()
        _apply(scan_root, [_package(versions=[_module_version()])])
        events_before = ChangeEvent.objects.count()

        with pytest.raises(EmptySnapshotError, match='would remove all'):
            _apply(scan_root, [])

        assert Package.objects.count() == 1
        assert Version.objects.count() == 1
        assert ChangeEvent.objects.count() == events_before

    def test_should_leave_the_scan_root_untouched_when_it_refuses(self) -> None:
        # The refusal happens inside `apply_snapshot`'s `transaction.atomic()`,
        # so the stamping in `_stamp_scan_root` must roll back with everything
        # else — a root left marked healthy with a fresh `last_scanned` would
        # report that the wipe-that-did-not-happen had succeeded.
        scan_root = _scan_root()
        _apply(scan_root, [_package(versions=[_module_version()])])
        scan_root.refresh_from_db()
        scanned_before, count_before = scan_root.last_scanned, scan_root.item_count

        with pytest.raises(EmptySnapshotError):
            _apply(
                scan_root,
                [],
                declaration=_declaration(
                    root=scan_root.path,
                    kind=scan_root.kind,
                    scanned_at=SERVER_NOW + timedelta(days=1),
                ),
            )

        scan_root.refresh_from_db()
        assert (scan_root.last_scanned, scan_root.item_count) == (scanned_before, count_before)

    def test_should_allow_an_empty_snapshot_when_the_root_is_already_empty(self) -> None:
        # Nothing to lose, so nothing to guard. This is the ordinary first
        # scan of a root that genuinely holds no modules yet.
        report = _apply(_scan_root(), [])

        assert (report.added, report.updated, report.removed) == (0, 0, 0)

    def test_should_allow_a_snapshot_that_removes_all_but_one_version(self) -> None:
        """The guard is about *total* loss, not about large removals.

        Deleting 99 of 100 packages is a legitimate thing for an
        administrator to have done, and a threshold that second-guessed it
        would refuse real scans. Only zero is unambiguous.
        """
        scan_root = _scan_root()
        _apply(
            scan_root,
            [
                _package(name='keeper', versions=[_module_version()]),
                _package(name='doomed', versions=[_module_version()]),
            ],
        )

        report = _apply(scan_root, [_package(name='keeper', versions=[_module_version()])])

        assert {package.name for package in Package.objects.all()} == {'keeper'}
        assert report.removed >= 1

    def test_should_not_refuse_when_another_root_holds_the_versions(self) -> None:
        # The guard reads only the root being applied to. A second root's
        # contents are not this snapshot's to keep or remove, and counting
        # them would let a populated neighbour mask a real wipe.
        populated = _scan_root(path=MODULE_ROOT)
        _apply(populated, [_package(versions=[_module_version()])])
        empty_root = _scan_root(path='/idia/software/other-modules')

        report = _apply(empty_root, [])

        assert (report.added, report.updated, report.removed) == (0, 0, 0)
        assert Package.objects.count() == 1
