"""Tests for the software-catalogue domain model.

Version ordering and the module/container discriminator are the two places a
bug would be silent rather than loud, so they get the heaviest coverage here:
`version_sort_key` is tested directly as a pure function (no database), and
`Version` ordering is also exercised end-to-end against a real queryset so a
regression in either the key or `Meta.ordering` shows up.
"""

from __future__ import annotations

import hashlib
from typing import get_args

import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection
from django.db.utils import DataError
from django.utils import timezone

from ilifu_catalog.software.models import (
    DEFAULT_DOMAINS,
    UNCATEGORISED_DOMAIN_SLUG,
    Binary,
    BinaryDiscoveryMethod,
    CategoryRule,
    CategoryRuleType,
    ChangeEvent,
    ChangeEventKind,
    CollectorToken,
    Domain,
    EnvVar,
    Library,
    LibraryEcosystem,
    ManPage,
    ManPageDiscoveryMethod,
    Package,
    ScanRoot,
    ScanRootStatus,
    SoftwareKind,
    Version,
    hash_token,
    version_sort_key,
)
from ilifu_contracts.snapshot import (
    MAX_LIBRARY_NAME_LENGTH,
    MAX_LIBRARY_VERSION_LENGTH,
    LibraryPayload,
)

pytestmark = pytest.mark.django_db


def _make_domain(name: str = 'Test Domain', slug: str = 'test-domain') -> Domain:
    # NOTE: deliberately not one of the six seeded `DEFAULT_DOMAINS` slugs —
    # those already exist in every test's starting state (the data migration
    # runs once when the test database is built, not per test), so reusing
    # one of their slugs here would collide with the seeded row.
    return Domain.objects.create(name=name, slug=slug, display_order=1)


def _make_scan_root(kind: str = SoftwareKind.MODULE, path: str = '/cvmfs/modules') -> ScanRoot:
    return ScanRoot.objects.create(path=path, kind=kind)


def _make_package(domain: Domain, **overrides: object) -> Package:
    fields: dict[str, object] = {
        'slug': 'samtools',
        'name': 'samtools',
        'domain': domain,
        'source': SoftwareKind.MODULE,
        'blurb': 'Tools for manipulating alignment data.',
    }
    fields.update(overrides)
    return Package.objects.create(**fields)  # type: ignore[arg-type]


def _make_module_version(
    package: Package, scan_root: ScanRoot, version: str, **overrides: object
) -> Version:
    fields: dict[str, object] = {
        'package': package,
        'scan_root': scan_root,
        'version': version,
        'prefix': '/cvmfs/modules/samtools/' + version,
        'modulefile': '/cvmfs/modules/lua/samtools/' + version + '.lua',
        'record_type': SoftwareKind.MODULE,
        'binaries_discovered_via': BinaryDiscoveryMethod.MODULE_PATH_WALK,
        'manpages_discovered_via': ManPageDiscoveryMethod.MODULE_MANPATH_WALK,
        'last_scanned': timezone.now(),
    }
    fields.update(overrides)
    return Version.objects.create(**fields)  # type: ignore[arg-type]


def _make_container_version(
    package: Package, scan_root: ScanRoot, version: str, **overrides: object
) -> Version:
    fields: dict[str, object] = {
        'package': package,
        'scan_root': scan_root,
        'version': version,
        'image_path': '/containers/samtools_' + version + '.sif',
        'image_digest': 'sha256:' + hashlib.sha256(version.encode()).hexdigest(),
        'record_type': SoftwareKind.CONTAINER,
        'binaries_discovered_via': BinaryDiscoveryMethod.CONTAINER_PATH_WALK,
        'manpages_discovered_via': ManPageDiscoveryMethod.CONTAINER_MANPATH_WALK,
        'last_scanned': timezone.now(),
    }
    fields.update(overrides)
    return Version.objects.create(**fields)  # type: ignore[arg-type]


# --- Domain -----------------------------------------------------------------


def test_should_order_domains_by_display_order_then_name() -> None:
    Domain.objects.create(name='Zeta Domain', slug='zeta-domain', display_order=50)
    Domain.objects.create(name='Alpha Domain', slug='alpha-domain', display_order=49)

    names = list(
        Domain.objects.filter(slug__in=['zeta-domain', 'alpha-domain']).values_list(
            'name', flat=True
        )
    )

    assert names == ['Alpha Domain', 'Zeta Domain']


def test_should_reject_a_duplicate_domain_slug() -> None:
    Domain.objects.create(name='Custom Domain', slug='custom-domain', display_order=1)

    with pytest.raises(IntegrityError):
        Domain.objects.create(name='Something else', slug='custom-domain', display_order=2)


def test_should_render_the_domain_name_as_its_string_representation() -> None:
    domain = _make_domain()

    assert str(domain) == 'Test Domain'


# --- CategoryRule -------------------------------------------------------------


def test_should_accept_a_valid_regex_rule_on_clean() -> None:
    domain = _make_domain()
    rule = CategoryRule(pattern=r'^py\d', rule_type=CategoryRuleType.REGEX, domain=domain)

    rule.clean()  # must not raise


def test_should_reject_an_invalid_regex_rule_on_clean() -> None:
    domain = _make_domain()
    rule = CategoryRule(pattern='py(3', rule_type=CategoryRuleType.REGEX, domain=domain)

    with pytest.raises(ValidationError, match='not a valid regular expression'):
        rule.clean()


def test_should_not_validate_a_keyword_pattern_as_a_regular_expression() -> None:
    domain = _make_domain()
    # "c++" is not a valid regex (dangling quantifier) but is a perfectly
    # good literal keyword, and must not be rejected.
    rule = CategoryRule(pattern='c++', rule_type=CategoryRuleType.KEYWORD, domain=domain)

    rule.clean()  # must not raise


def test_should_render_the_pattern_type_and_domain_as_its_string_representation() -> None:
    domain = _make_domain()
    rule = CategoryRule.objects.create(pattern='bwa', domain=domain)

    assert str(rule) == f"'bwa' (keyword) → domain #{domain.id}"


# --- ScanRoot -----------------------------------------------------------------


def test_should_default_a_new_scan_root_to_queued_and_enabled() -> None:
    scan_root = ScanRoot.objects.create(path='/cvmfs/modules', kind=SoftwareKind.MODULE)

    assert scan_root.enabled is True
    assert scan_root.status == ScanRootStatus.QUEUED
    assert scan_root.last_scanned is None
    assert scan_root.item_count == 0


def test_should_reject_a_duplicate_scan_root_path() -> None:
    ScanRoot.objects.create(path='/cvmfs/modules', kind=SoftwareKind.MODULE)

    with pytest.raises(IntegrityError):
        ScanRoot.objects.create(path='/cvmfs/modules', kind=SoftwareKind.CONTAINER)


def test_should_render_the_path_as_its_string_representation() -> None:
    scan_root = _make_scan_root(path='/cvmfs/modules')

    assert str(scan_root) == '/cvmfs/modules'


# --- Package ------------------------------------------------------------------


def test_should_reject_a_duplicate_package_slug() -> None:
    domain = _make_domain()
    _make_package(domain, slug='samtools', name='samtools')

    with pytest.raises(IntegrityError):
        _make_package(domain, slug='samtools', name='samtools-again')


def test_should_protect_a_domain_that_still_has_packages() -> None:
    domain = _make_domain()
    _make_package(domain)

    with pytest.raises(IntegrityError):
        domain.delete()


def test_should_render_the_package_name_as_its_string_representation() -> None:
    domain = _make_domain()
    package = _make_package(domain, name='samtools')

    assert str(package) == 'samtools'


# --- version_sort_key (pure function, no database) ----------------------------


@pytest.mark.parametrize(
    ('older', 'newer'),
    [
        ('6.9.0', '6.10.0'),
        ('2.1', '2.9'),
        ('2.9', '2.10'),
        ('1.0', '1.0.1'),
        ('1.2.3', '1.10.0'),
        ('3.11-cuda9.0', '3.11-cuda12.1'),
        ('0.9', '1.0'),
        ('v1', 'v2'),
        ('v9', 'v10'),
    ],
)
def test_should_order_newer_after_older_by_sort_key(older: str, newer: str) -> None:
    assert version_sort_key(older) < version_sort_key(newer)


def test_should_produce_the_same_sort_key_for_the_same_version_string() -> None:
    assert version_sort_key('6.10.0') == version_sort_key('6.10.0')


def test_should_produce_a_different_sort_key_for_differently_padded_numbers() -> None:
    assert version_sort_key('6.9.0') != version_sort_key('6.10.0')


def test_should_not_crash_on_a_version_with_no_digits() -> None:
    assert version_sort_key('latest') == 'latest'


def test_should_not_crash_on_an_empty_version_string() -> None:
    assert version_sort_key('') == ''


def test_should_fit_the_sort_key_column_when_the_version_string_is_at_its_maximum_length() -> None:
    """The padded key is several times longer than the string it came from.

    Every digit run is widened to ten characters, so the worst case — a
    maximum-length version alternating single digits and separators — expands
    by roughly 5.5x. If `sort_key`'s column is narrower than that, a legal
    `version` value aborts the whole snapshot with a `DataError`.
    """
    version_max_length = Version._meta.get_field('version').max_length
    sort_key_max_length = Version._meta.get_field('sort_key').max_length
    assert version_max_length is not None
    assert sort_key_max_length is not None

    worst_case_version = ('1.' * version_max_length)[:version_max_length]

    assert len(version_sort_key(worst_case_version)) <= sort_key_max_length


# --- Version ------------------------------------------------------------------


def test_should_populate_sort_key_on_save() -> None:
    domain = _make_domain()
    package = _make_package(domain)
    scan_root = _make_scan_root()

    version = _make_module_version(package, scan_root, '6.10.0')

    assert version.sort_key == version_sort_key('6.10.0')


def test_should_save_a_version_whose_string_is_at_the_fields_maximum_length() -> None:
    domain = _make_domain()
    package = _make_package(domain)
    scan_root = _make_scan_root()
    version_max_length = Version._meta.get_field('version').max_length
    assert version_max_length is not None
    worst_case_version = ('1.' * version_max_length)[:version_max_length]

    version = _make_module_version(package, scan_root, worst_case_version)

    version.refresh_from_db()
    assert version.sort_key == version_sort_key(worst_case_version)


def test_should_order_versions_of_a_package_newest_first() -> None:
    domain = _make_domain()
    package = _make_package(domain)
    scan_root = _make_scan_root()
    for version_string in ('6.9.0', '6.10.0', '6.2.1'):
        _make_module_version(package, scan_root, version_string)

    ordered = list(package.versions.values_list('version', flat=True))

    assert ordered == ['6.10.0', '6.9.0', '6.2.1']


def test_should_reject_a_duplicate_version_string_within_the_same_package() -> None:
    domain = _make_domain()
    package = _make_package(domain)
    scan_root = _make_scan_root()
    _make_module_version(package, scan_root, '6.10.0')

    with pytest.raises(IntegrityError):
        _make_module_version(package, scan_root, '6.10.0')


def test_should_allow_the_same_version_string_on_different_packages() -> None:
    domain = _make_domain()
    scan_root = _make_scan_root()
    samtools = _make_package(domain, slug='samtools', name='samtools')
    bcftools = _make_package(domain, slug='bcftools', name='bcftools')

    _make_module_version(samtools, scan_root, '1.19')
    _make_module_version(bcftools, scan_root, '1.19')  # must not raise


def test_should_accept_a_well_formed_module_version_on_clean() -> None:
    domain = _make_domain()
    package = _make_package(domain)
    scan_root = _make_scan_root()
    version = _make_module_version(package, scan_root, '6.10.0')

    version.clean()  # must not raise


def test_should_accept_a_well_formed_container_version_on_clean() -> None:
    domain = _make_domain()
    package = _make_package(domain, source=SoftwareKind.CONTAINER)
    scan_root = _make_scan_root(kind=SoftwareKind.CONTAINER, path='/containers')
    version = _make_container_version(package, scan_root, '1.0.0')

    version.clean()  # must not raise


def test_should_default_the_definition_file_to_null_when_a_version_is_created() -> None:
    """NULL means "no scan has ever recorded one" — distinct from '', which
    means a scan looked and the image records none."""
    domain = _make_domain()
    package = _make_package(domain, source=SoftwareKind.CONTAINER)
    scan_root = _make_scan_root(kind=SoftwareKind.CONTAINER, path='/containers')

    version = _make_container_version(package, scan_root, '1.0.0')

    assert version.deffile is None


def test_should_accept_a_container_version_carrying_a_definition_file_on_clean() -> None:
    domain = _make_domain()
    package = _make_package(domain, source=SoftwareKind.CONTAINER)
    scan_root = _make_scan_root(kind=SoftwareKind.CONTAINER, path='/containers')
    version = _make_container_version(
        package, scan_root, '1.0.0', deffile='Bootstrap: docker\nFrom: ubuntu:22.04'
    )

    version.clean()  # must not raise


def test_should_reject_a_module_version_carrying_a_definition_file_on_clean() -> None:
    domain = _make_domain()
    package = _make_package(domain)
    scan_root = _make_scan_root()
    version = _make_module_version(package, scan_root, '6.10.0')
    version.deffile = ''

    with pytest.raises(ValidationError, match='definition file'):
        version.clean()


def test_should_reject_a_version_with_neither_module_nor_container_fields_set() -> None:
    domain = _make_domain()
    package = _make_package(domain)
    scan_root = _make_scan_root()
    version = Version(
        package=package,
        scan_root=scan_root,
        version='1.0',
        record_type=SoftwareKind.MODULE,
        binaries_discovered_via=BinaryDiscoveryMethod.MODULE_PATH_WALK,
        manpages_discovered_via=ManPageDiscoveryMethod.MODULE_MANPATH_WALK,
        last_scanned=timezone.now(),
    )

    with pytest.raises(ValidationError, match='exactly one of'):
        version.clean()


def test_should_reject_a_version_with_a_partial_module_field_set() -> None:
    domain = _make_domain()
    package = _make_package(domain)
    scan_root = _make_scan_root()
    version = Version(
        package=package,
        scan_root=scan_root,
        version='1.0',
        prefix='/cvmfs/modules/samtools/1.0',
        record_type=SoftwareKind.MODULE,
        binaries_discovered_via=BinaryDiscoveryMethod.MODULE_PATH_WALK,
        manpages_discovered_via=ManPageDiscoveryMethod.MODULE_MANPATH_WALK,
        last_scanned=timezone.now(),
    )

    with pytest.raises(ValidationError, match='exactly one of'):
        version.clean()


def test_should_reject_a_version_with_both_module_and_container_fields_set() -> None:
    domain = _make_domain()
    package = _make_package(domain)
    scan_root = _make_scan_root()
    version = Version(
        package=package,
        scan_root=scan_root,
        version='1.0',
        prefix='/cvmfs/modules/samtools/1.0',
        modulefile='/cvmfs/modules/lua/samtools/1.0.lua',
        image_path='/containers/samtools_1.0.sif',
        image_digest='sha256:abc',
        record_type=SoftwareKind.MODULE,
        binaries_discovered_via=BinaryDiscoveryMethod.MODULE_PATH_WALK,
        manpages_discovered_via=ManPageDiscoveryMethod.MODULE_MANPATH_WALK,
        last_scanned=timezone.now(),
    )

    with pytest.raises(ValidationError, match='exactly one of'):
        version.clean()


def test_should_render_the_package_id_and_version_as_its_string_representation() -> None:
    domain = _make_domain()
    package = _make_package(domain)
    scan_root = _make_scan_root()
    version = _make_module_version(package, scan_root, '6.10.0')

    assert str(version) == f'{package.id}/6.10.0'


def test_should_cascade_delete_versions_when_their_package_is_deleted() -> None:
    domain = _make_domain()
    package = _make_package(domain)
    scan_root = _make_scan_root()
    _make_module_version(package, scan_root, '1.0')

    package.delete()

    assert Version.objects.count() == 0


# --- Binary --------------------------------------------------------------------


def test_should_reject_a_duplicate_binary_name_on_the_same_version() -> None:
    domain = _make_domain()
    package = _make_package(domain)
    scan_root = _make_scan_root()
    version = _make_module_version(package, scan_root, '1.0')
    Binary.objects.create(version=version, name='samtools', path='/cvmfs/.../bin/samtools')

    with pytest.raises(IntegrityError):
        Binary.objects.create(version=version, name='samtools', path='/other/path')


def test_should_default_has_man_to_false() -> None:
    domain = _make_domain()
    package = _make_package(domain)
    scan_root = _make_scan_root()
    version = _make_module_version(package, scan_root, '1.0')

    binary = Binary.objects.create(version=version, name='samtools', path='/bin/samtools')

    assert binary.has_man is False


def test_should_render_the_binary_name_as_its_string_representation() -> None:
    domain = _make_domain()
    package = _make_package(domain)
    scan_root = _make_scan_root()
    version = _make_module_version(package, scan_root, '1.0')

    binary = Binary.objects.create(version=version, name='samtools', path='/bin/samtools')

    assert str(binary) == 'samtools'


# --- Library -------------------------------------------------------------------


def test_should_offer_exactly_the_ecosystems_the_contract_allows() -> None:
    """The model's choices and the wire contract's literal must agree.

    They are declared in two packages that never import each other, so
    nothing but this test connects them — and a value added on one side alone
    surfaces as a 422 from a cluster login node, which is a long way from the
    line that caused it.
    """
    contract_values = set(get_args(LibraryPayload.model_fields['ecosystem'].annotation))

    assert set(LibraryEcosystem.values) == contract_values


@pytest.mark.parametrize(
    ('field_name', 'contract_limit'),
    [('name', MAX_LIBRARY_NAME_LENGTH), ('library_version', MAX_LIBRARY_VERSION_LENGTH)],
)
def test_should_bound_the_contract_at_exactly_the_column_that_stores_it(
    field_name: str, contract_limit: int
) -> None:
    """The contract's length limit and the column's must agree, both ways.

    Too loose and an over-long value from a third-party metadata file reaches
    Postgres as a `DataError`, aborting the whole ingest transaction — and
    identically on every rescan, so one library costs the root every future
    scan. Too tight and real libraries are refused with a 422 for no reason.

    Like the ecosystem test above, the two declarations live in packages that
    never import each other, so nothing but this connects them.
    """
    assert Library._meta.get_field(field_name).max_length == contract_limit


def test_should_reject_a_duplicate_library_name_in_the_same_ecosystem_on_one_version() -> None:
    domain = _make_domain()
    package = _make_package(domain)
    scan_root = _make_scan_root()
    version = _make_module_version(package, scan_root, '1.0')
    Library.objects.create(
        version=version, ecosystem=LibraryEcosystem.R, name='dplyr', library_version='1.1.4'
    )

    with pytest.raises(IntegrityError):
        Library.objects.create(
            version=version, ecosystem=LibraryEcosystem.R, name='dplyr', library_version='1.1.3'
        )


def test_should_allow_one_name_in_both_ecosystems_on_the_same_version() -> None:
    # `jsonlite` is on CRAN and on PyPI, and they are unrelated projects — so
    # the uniqueness key has to include the ecosystem.
    domain = _make_domain()
    package = _make_package(domain)
    scan_root = _make_scan_root()
    version = _make_module_version(package, scan_root, '1.0')

    Library.objects.create(
        version=version, ecosystem=LibraryEcosystem.R, name='jsonlite', library_version='1.8.9'
    )
    Library.objects.create(
        version=version, ecosystem=LibraryEcosystem.PYTHON, name='jsonlite', library_version='0.1.0'
    )

    assert version.libraries.count() == 2


def test_should_delete_libraries_when_their_version_is_deleted() -> None:
    domain = _make_domain()
    package = _make_package(domain)
    scan_root = _make_scan_root()
    version = _make_module_version(package, scan_root, '1.0')
    Library.objects.create(
        version=version, ecosystem=LibraryEcosystem.PYTHON, name='numpy', library_version='2.1.0'
    )

    version.delete()

    assert Library.objects.count() == 0


def test_should_render_the_library_name_and_version_as_its_string_representation() -> None:
    domain = _make_domain()
    package = _make_package(domain)
    scan_root = _make_scan_root()
    version = _make_module_version(package, scan_root, '1.0')

    library = Library.objects.create(
        version=version, ecosystem=LibraryEcosystem.PYTHON, name='numpy', library_version='2.1.0'
    )

    assert str(library) == 'numpy 2.1.0'


def test_should_populate_the_library_search_vector_on_a_bulk_created_row() -> None:
    """Ingest writes libraries with `bulk_create`, which fires no `post_save`.

    So the vector has to come from a database trigger, exactly as `Binary`'s
    does — without one, every library would be invisible to search while
    looking perfectly correct in the detail pane.
    """
    domain = _make_domain()
    package = _make_package(domain)
    scan_root = _make_scan_root()
    version = _make_module_version(package, scan_root, '1.0')

    Library.objects.bulk_create(
        [
            Library(
                version=version,
                ecosystem=LibraryEcosystem.PYTHON,
                name='numpy',
                library_version='2.1.0',
            )
        ]
    )

    assert Library.objects.filter(search_vector='numpy').exists()


# --- ManPage ---------------------------------------------------------------------


def test_should_reject_a_duplicate_manpage_name_and_section_on_the_same_version() -> None:
    domain = _make_domain()
    package = _make_package(domain)
    scan_root = _make_scan_root()
    version = _make_module_version(package, scan_root, '1.0')
    ManPage.objects.create(version=version, name='samtools', section=1, roff_source='.TH x')

    with pytest.raises(IntegrityError):
        ManPage.objects.create(version=version, name='samtools', section=1, roff_source='.TH y')


def test_should_allow_the_same_manpage_name_in_a_different_section() -> None:
    domain = _make_domain()
    package = _make_package(domain)
    scan_root = _make_scan_root()
    version = _make_module_version(package, scan_root, '1.0')
    ManPage.objects.create(version=version, name='printf', section=1, roff_source='.TH x')

    ManPage.objects.create(version=version, name='printf', section=3, roff_source='.TH y')  # ok


def test_should_render_the_name_and_section_as_its_string_representation() -> None:
    domain = _make_domain()
    package = _make_package(domain)
    scan_root = _make_scan_root()
    version = _make_module_version(package, scan_root, '1.0')
    man_page = ManPage.objects.create(
        version=version, name='printf', section=3, roff_source='.TH x'
    )

    assert str(man_page) == 'printf(3)'


@pytest.mark.parametrize('section', [0, 10])
def test_should_reject_a_manpage_section_outside_one_to_nine(section: int) -> None:
    domain = _make_domain()
    package = _make_package(domain)
    scan_root = _make_scan_root()
    version = _make_module_version(package, scan_root, '1.0')

    with pytest.raises((IntegrityError, DataError)):
        ManPage.objects.create(version=version, name='x', section=section, roff_source='.TH x')


# --- EnvVar ------------------------------------------------------------------------


def test_should_order_env_vars_by_key_then_position() -> None:
    domain = _make_domain()
    package = _make_package(domain)
    scan_root = _make_scan_root()
    version = _make_module_version(package, scan_root, '1.0')
    EnvVar.objects.create(version=version, key='PATH', value='/b/bin', position=1)
    EnvVar.objects.create(version=version, key='PATH', value='/a/bin', position=0)

    values = list(version.env_vars.values_list('value', flat=True))

    assert values == ['/a/bin', '/b/bin']


def test_should_allow_multiple_values_for_the_same_key() -> None:
    domain = _make_domain()
    package = _make_package(domain)
    scan_root = _make_scan_root()
    version = _make_module_version(package, scan_root, '1.0')
    EnvVar.objects.create(version=version, key='MANPATH', value='/a/man', position=0)

    EnvVar.objects.create(version=version, key='MANPATH', value='/b/man', position=1)  # ok

    assert version.env_vars.filter(key='MANPATH').count() == 2


def test_should_reject_a_duplicate_position_for_the_same_key() -> None:
    domain = _make_domain()
    package = _make_package(domain)
    scan_root = _make_scan_root()
    version = _make_module_version(package, scan_root, '1.0')
    EnvVar.objects.create(version=version, key='PATH', value='/a/bin', position=0)

    with pytest.raises(IntegrityError):
        EnvVar.objects.create(version=version, key='PATH', value='/b/bin', position=0)


def test_should_render_the_key_and_value_as_its_string_representation() -> None:
    domain = _make_domain()
    package = _make_package(domain)
    scan_root = _make_scan_root()
    version = _make_module_version(package, scan_root, '1.0')

    env_var = EnvVar.objects.create(version=version, key='PATH', value='/a/bin', position=0)

    assert str(env_var) == 'PATH=/a/bin'


# --- ChangeEvent ----------------------------------------------------------------------


def test_should_stamp_a_change_event_with_the_current_time_on_create() -> None:
    scan_root = _make_scan_root()

    before = timezone.now()
    event = ChangeEvent.objects.create(
        kind=ChangeEventKind.ADDED, target_description='samtools/1.19', scan_root=scan_root
    )
    after = timezone.now()

    assert before <= event.timestamp <= after


def test_should_order_change_events_newest_first() -> None:
    scan_root = _make_scan_root()
    first = ChangeEvent.objects.create(
        kind=ChangeEventKind.ADDED, target_description='first', scan_root=scan_root
    )
    second = ChangeEvent.objects.create(
        kind=ChangeEventKind.UPDATED, target_description='second', scan_root=scan_root
    )

    ordered = list(ChangeEvent.objects.values_list('target_description', flat=True))

    assert ordered == ['second', 'first']
    assert first.id != second.id


def test_should_render_the_kind_and_target_as_its_string_representation() -> None:
    scan_root = _make_scan_root()
    event = ChangeEvent.objects.create(
        kind=ChangeEventKind.ADDED, target_description='samtools/1.19', scan_root=scan_root
    )

    assert str(event) == 'added: samtools/1.19'


# --- CollectorToken --------------------------------------------------------------------


def test_should_never_store_the_plaintext_token() -> None:
    token, raw_token = CollectorToken.issue(name='login-node-collector')

    assert token.token_hash == hash_token(raw_token)
    assert raw_token not in token.token_hash


def test_should_confirm_a_matching_raw_token() -> None:
    token, raw_token = CollectorToken.issue(name='login-node-collector')

    assert token.matches(raw_token) is True


def test_should_reject_a_non_matching_raw_token() -> None:
    token, _raw_token = CollectorToken.issue(name='login-node-collector')

    assert token.matches('some-other-token') is False


def test_should_produce_a_deterministic_hash_for_the_same_raw_token() -> None:
    assert hash_token('abc123') == hash_token('abc123')


def test_should_produce_different_hashes_for_different_raw_tokens() -> None:
    assert hash_token('abc123') != hash_token('xyz789')


def test_should_scope_a_collector_token_to_its_allowed_roots() -> None:
    module_root = _make_scan_root(path='/cvmfs/modules')
    container_root = _make_scan_root(kind=SoftwareKind.CONTAINER, path='/containers')
    token, _raw_token = CollectorToken.issue(name='module-scanner')
    token.allowed_roots.add(module_root)

    assert list(token.allowed_roots.all()) == [module_root]
    assert container_root not in token.allowed_roots.all()


def test_should_reject_a_duplicate_collector_token_name() -> None:
    CollectorToken.issue(name='login-node-collector')

    with pytest.raises(IntegrityError):
        CollectorToken.objects.create(name='login-node-collector', token_hash='x' * 64)


def test_should_render_the_token_name_as_its_string_representation() -> None:
    token, _raw_token = CollectorToken.issue(name='login-node-collector')

    assert str(token) == 'login-node-collector'


# --- pg_trgm extension --------------------------------------------------------------------


def test_should_enable_the_pg_trgm_extension() -> None:
    with connection.cursor() as cursor:
        cursor.execute("SELECT 1 FROM pg_extension WHERE extname = 'pg_trgm'")
        row = cursor.fetchone()

    assert row is not None


# --- Default domain seed data -----------------------------------------------------------


def test_should_seed_the_six_default_domains_via_migration() -> None:
    seeded_slugs = set(Domain.objects.values_list('slug', flat=True))

    assert seeded_slugs == {slug for _name, slug in DEFAULT_DOMAINS}


def test_should_seed_uncategorised_as_the_last_domain_by_display_order() -> None:
    uncategorised = Domain.objects.get(slug=UNCATEGORISED_DOMAIN_SLUG)
    highest_order = max(domain.display_order for domain in Domain.objects.all())

    assert uncategorised.display_order == highest_order
