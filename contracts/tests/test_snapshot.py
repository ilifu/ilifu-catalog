"""Tests for the shared snapshot payload schema.

These models are the contract boundary between the collector and the server:
every rejection case here is a payload shape the diff engine must never see.
"""

import hashlib
import json
from datetime import UTC, datetime
from typing import Any, Literal

import pytest
from pydantic import ValidationError

from ilifu_contracts.snapshot import (
    BinaryPayload,
    LibraryPayload,
    ManPagePayload,
    PackagePayload,
    SnapshotAccepted,
    SnapshotBatch,
    SnapshotComplete,
    SnapshotOpen,
    SnapshotOpened,
    SnapshotResult,
    VersionPayload,
)

SCANNED_AT = datetime(2026, 7, 28, 9, 0, 0, tzinfo=UTC)


# NOTE: these helpers return `dict[str, Any]` (not a precise TypedDict) because
# every test in this module needs to override a *different* subset of fields
# to construct a deliberately-invalid payload (e.g. `modulefile=None` alone).
# A TypedDict with all-optional keys would give the same `Any`-at-the-value
# level result with more ceremony; plain `Any` keeps the rejection tests short
# without weakening the model's own field types, which are what's under test.
def _module_version(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        'version': '1.2.3',
        'prefix': '/cvmfs/soft.ilifu.ac.za/modules/example/1.2.3',
        'modulefile': '/cvmfs/soft.ilifu.ac.za/modules/example/1.2.3.lua',
        'image_path': None,
        'image_digest': None,
        'env': {'PATH': ['/example/1.2.3/bin'], 'MANPATH': ['/example/1.2.3/man']},
        'binaries': [],
        'manpages': [],
    }
    payload.update(overrides)
    return payload


def _container_version(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        'version': '2.0.0',
        'prefix': None,
        'modulefile': None,
        'image_path': '/cvmfs/singularity/example_2.0.0.sif',
        'image_digest': 'sha256:' + 'a' * 64,
        'env': {'PATH': ['/usr/bin', '/usr/local/bin']},
        'binaries': [],
        'manpages': [],
    }
    payload.update(overrides)
    return payload


class TestVersionPayloadDiscriminator:
    def test_should_accept_version_when_module_fields_are_set(self) -> None:
        version = VersionPayload(**_module_version())

        assert version.prefix is not None
        assert version.modulefile is not None
        assert version.image_path is None
        assert version.image_digest is None

    def test_should_accept_version_when_container_fields_are_set(self) -> None:
        version = VersionPayload(**_container_version())

        assert version.image_path is not None
        assert version.image_digest is not None
        assert version.prefix is None
        assert version.modulefile is None

    def test_should_reject_version_when_both_module_and_container_fields_set(self) -> None:
        with pytest.raises(ValidationError, match='exactly one of'):
            VersionPayload(
                **_module_version(
                    image_path='/cvmfs/singularity/example_2.0.0.sif',
                    image_digest='sha256:' + 'a' * 64,
                )
            )

    def test_should_reject_version_when_neither_module_nor_container_fields_set(self) -> None:
        with pytest.raises(ValidationError, match='exactly one of'):
            VersionPayload(**_module_version(prefix=None, modulefile=None))

    def test_should_reject_version_when_prefix_set_without_modulefile(self) -> None:
        with pytest.raises(ValidationError, match='exactly one of'):
            VersionPayload(**_module_version(modulefile=None))

    def test_should_reject_version_when_modulefile_set_without_prefix(self) -> None:
        with pytest.raises(ValidationError, match='exactly one of'):
            VersionPayload(**_module_version(prefix=None))

    def test_should_reject_version_when_image_path_set_without_digest(self) -> None:
        with pytest.raises(ValidationError, match='exactly one of'):
            VersionPayload(**_container_version(image_digest=None))

    def test_should_reject_version_when_image_digest_set_without_path(self) -> None:
        with pytest.raises(ValidationError, match='exactly one of'):
            VersionPayload(**_container_version(image_path=None))


class TestVersionPayloadDeffile:
    def test_should_default_the_deffile_to_none_when_a_collector_omits_it(self) -> None:
        version = VersionPayload(**_container_version())

        assert version.deffile is None

    def test_should_carry_the_definition_file_when_a_container_version_records_one(self) -> None:
        deffile = 'Bootstrap: docker\nFrom: ubuntu:22.04'

        version = VersionPayload(**_container_version(deffile=deffile))

        assert version.deffile == deffile

    def test_should_accept_an_empty_deffile_when_the_image_records_none(self) -> None:
        version = VersionPayload(**_container_version(deffile=''))

        assert version.deffile == ''
        assert version.deffile is not None

    def test_should_reject_a_deffile_on_a_module_version(self) -> None:
        with pytest.raises(ValidationError, match='definition file'):
            VersionPayload(**_module_version(deffile='Bootstrap: docker'))

    def test_should_reject_an_empty_deffile_on_a_module_version(self) -> None:
        with pytest.raises(ValidationError, match='definition file'):
            VersionPayload(**_module_version(deffile=''))


class TestVersionPayloadVersionString:
    def test_should_reject_version_when_version_string_is_empty(self) -> None:
        with pytest.raises(ValidationError, match='version must not be empty'):
            VersionPayload(**_module_version(version=''))

    def test_should_reject_version_when_version_string_is_whitespace_only(self) -> None:
        with pytest.raises(ValidationError, match='version must not be empty'):
            VersionPayload(**_module_version(version='   '))


class TestManPagePayloadSection:
    @pytest.mark.parametrize('section', [1, 3, 8, 9])
    def test_should_accept_manpage_when_section_is_a_standard_man_section(
        self, section: int
    ) -> None:
        manpage = ManPagePayload(name='ls', section=section, roff='.TH LS 1')

        assert manpage.section == section

    def test_should_reject_manpage_when_section_is_below_minimum(self) -> None:
        with pytest.raises(ValidationError):
            ManPagePayload(name='ls', section=0, roff='.TH LS 1')

    def test_should_reject_manpage_when_section_is_above_maximum(self) -> None:
        with pytest.raises(ValidationError):
            ManPagePayload(name='ls', section=10, roff='.TH LS 1')


class TestLibraryPayload:
    """Libraries installed *inside* a version's prefix — R libraries, Python
    distributions. `version` here is the library's own, not the enclosing
    `VersionPayload`'s: `numpy 2.1.0` inside `python/3.13.2`.
    """

    def test_should_accept_a_library_when_ecosystem_name_and_version_are_set(self) -> None:
        library = LibraryPayload(ecosystem='python', name='numpy', version='2.1.0')

        assert (library.ecosystem, library.name, library.version) == ('python', 'numpy', '2.1.0')

    @pytest.mark.parametrize('ecosystem', ['r', 'python'])
    def test_should_accept_every_ecosystem_the_scanner_can_produce(self, ecosystem: str) -> None:
        assert LibraryPayload(ecosystem=ecosystem, name='x', version='1').ecosystem == ecosystem  # type: ignore[arg-type]

    def test_should_reject_an_ecosystem_the_scanner_cannot_produce(self) -> None:
        with pytest.raises(ValidationError):
            LibraryPayload(ecosystem='cran', name='dplyr', version='1.1.4')  # type: ignore[arg-type]

    @pytest.mark.parametrize(('name', 'version'), [('', '1.0'), ('  ', '1.0'), ('numpy', '')])
    def test_should_reject_a_library_that_cannot_say_what_it_is(
        self, name: str, version: str
    ) -> None:
        # A row that cannot name itself or its version has no value in a
        # catalogue whose whole purpose is answering "what is installed".
        with pytest.raises(ValidationError, match='non-empty'):
            LibraryPayload(ecosystem='python', name=name, version=version)

    @pytest.mark.parametrize(
        ('name', 'version'),
        [('n' * 201, '1.0.0'), ('numpy', 'v' * 101)],
        ids=['over-long name', 'over-long version'],
    )
    def test_should_reject_a_library_too_long_for_the_column_that_stores_it(
        self, name: str, version: str
    ) -> None:
        """Bounded here, or one bad metadata file poisons the root forever.

        Both values are read straight out of third-party files — thousands of
        `METADATA` and `DESCRIPTION` files nobody in this project wrote. The
        columns behind them are `max_length=200` and `100`, and an over-long
        value reaches Postgres as a `DataError` that aborts
        `apply_snapshot`'s whole `transaction.atomic()` block. Every
        subsequent rescan reads the same file and fails identically, so a
        single unlucky library costs the root every future scan.

        Refusing at the contract turns that into a 422 the collector reports
        against the one file responsible, before anything is staged.
        """
        with pytest.raises(ValidationError):
            LibraryPayload(ecosystem='python', name=name, version=version)

    @pytest.mark.parametrize(
        ('name', 'version'), [('n' * 200, '1.0.0'), ('numpy', 'v' * 100)], ids=['name', 'version']
    )
    def test_should_accept_a_library_that_exactly_fills_the_column(
        self, name: str, version: str
    ) -> None:
        # The bound has to be the column's, not one short of it: an off-by-one
        # here rejects real libraries for no reason and is invisible until one
        # of that exact length shows up.
        assert LibraryPayload(ecosystem='python', name=name, version=version).name == name

    def test_should_default_to_no_libraries_when_a_version_declares_none(self) -> None:
        version = VersionPayload.model_validate(_module_version())

        assert version.libraries == []

    def test_should_reject_two_libraries_sharing_an_ecosystem_and_name(self) -> None:
        """The diff keys on (ecosystem, name), so a duplicate is ambiguous.

        Caught here rather than in the diff engine, where "which of the two
        won" would depend on dict insertion order and change silently.
        """
        with pytest.raises(ValidationError, match='duplicate library'):
            VersionPayload.model_validate(
                _module_version(
                    libraries=[
                        {'ecosystem': 'python', 'name': 'numpy', 'version': '2.1.0'},
                        {'ecosystem': 'python', 'name': 'numpy', 'version': '1.26.4'},
                    ]
                )
            )

    def test_should_accept_one_name_in_two_ecosystems(self) -> None:
        # `jsonlite` in R and `jsonlite` on PyPI are different things, and a
        # prefix carrying both is not a duplicate.
        version = VersionPayload.model_validate(
            _module_version(
                libraries=[
                    {'ecosystem': 'r', 'name': 'jsonlite', 'version': '1.8.9'},
                    {'ecosystem': 'python', 'name': 'jsonlite', 'version': '0.1.0'},
                ]
            )
        )

        assert len(version.libraries) == 2


class TestSnapshotBatch:
    def test_should_require_a_batch_index(self) -> None:
        """No index, no idempotency — so the field is required, not defaulted.

        A default would let a collector omit it and have every chunk land on
        index 0, silently overwriting the previous one: the whole upload would
        reduce to its last batch and the `/complete` count check would be the
        only thing that noticed.
        """
        with pytest.raises(ValidationError):
            SnapshotBatch(packages=[])

    def test_should_reject_a_negative_batch_index(self) -> None:
        with pytest.raises(ValidationError):
            SnapshotBatch(batch_index=-1, packages=[])

    def test_should_accept_an_empty_batch(self) -> None:
        assert SnapshotBatch(batch_index=0, packages=[]).packages == []


class TestManPageBlobs:
    """Roff shipped once per batch, referenced by digest from each man page.

    Every version of a package carries its own full man page inventory, and
    adjacent versions ship near-identical pages: on the real cluster 6,448 man
    pages are only 3,469 distinct blobs, so 37% of the raw bytes are literal
    duplicates. gzip does not collapse them — its window is 32 KB and the
    copies sit megabytes apart — so the deduplication has to happen above the
    compressor, in the payload itself.
    """

    @staticmethod
    def _batch_referencing(digest: str, blobs: dict[str, str]) -> dict[str, Any]:
        return {
            'batch_index': 0,
            'blobs': blobs,
            'packages': [
                {
                    'name': 'samtools',
                    'versions': [
                        _module_version(
                            manpages=[{'name': 'samtools', 'section': 1, 'roff_sha256': digest}]
                        )
                    ],
                }
            ],
        }

    def test_should_resolve_nothing_when_a_batch_carries_no_blobs(self) -> None:
        assert SnapshotBatch(batch_index=0, packages=[]).blobs == {}

    def test_should_accept_a_man_page_that_references_a_blob_the_batch_carries(self) -> None:
        roff = '.TH SAMTOOLS 1\n'
        digest = hashlib.sha256(roff.encode()).hexdigest()

        batch = SnapshotBatch.model_validate(self._batch_referencing(digest, {digest: roff}))

        assert batch.packages[0].versions[0].manpages[0].roff_sha256 == digest
        assert batch.blobs[digest] == roff

    def test_should_reject_a_man_page_referencing_a_blob_the_batch_does_not_carry(self) -> None:
        digest = hashlib.sha256(b'.TH SAMTOOLS 1\n').hexdigest()

        with pytest.raises(ValidationError, match='references roff blob'):
            SnapshotBatch.model_validate(self._batch_referencing(digest, {}))

    def test_should_reject_a_blob_whose_key_is_not_its_own_digest(self) -> None:
        """A mis-keyed blob would attach one page's text to another page.

        Cheap to check and impossible to notice later: the roff renders, the
        page is titled correctly by its own `name`, and only the body is
        somebody else's.
        """
        digest = hashlib.sha256(b'.TH SAMTOOLS 1\n').hexdigest()

        with pytest.raises(ValidationError, match='does not match'):
            SnapshotBatch.model_validate(
                self._batch_referencing(digest, {digest: '.TH SOMETHING ELSE 1\n'})
            )

    def test_should_accept_a_man_page_that_carries_its_roff_inline(self) -> None:
        # Both forms stay legal, for the same reason the gzip middleware only
        # acts on requests that ask for it: a collector predating the blob
        # map must keep working against a server that understands one.
        batch = SnapshotBatch.model_validate(
            {
                'batch_index': 0,
                'packages': [
                    {
                        'name': 'samtools',
                        'versions': [
                            _module_version(
                                manpages=[
                                    {'name': 'samtools', 'section': 1, 'roff': '.TH SAMTOOLS 1\n'}
                                ]
                            )
                        ],
                    }
                ],
            }
        )

        assert batch.packages[0].versions[0].manpages[0].roff == '.TH SAMTOOLS 1\n'

    def test_should_reject_a_man_page_that_carries_neither_roff_nor_a_digest(self) -> None:
        with pytest.raises(ValidationError, match='exactly one'):
            ManPagePayload(name='ls', section=1)

    def test_should_reject_a_man_page_that_carries_both_roff_and_a_digest(self) -> None:
        with pytest.raises(ValidationError, match='exactly one'):
            ManPagePayload(
                name='ls',
                section=1,
                roff='.TH LS 1',
                roff_sha256=hashlib.sha256(b'.TH LS 1').hexdigest(),
            )


class TestBinaryPayload:
    def test_should_accept_binary_when_name_and_path_are_set(self) -> None:
        binary = BinaryPayload(name='ls', path='/usr/bin/ls')

        assert binary.name == 'ls'
        assert binary.path == '/usr/bin/ls'


class TestPackagePayloadName:
    def test_should_reject_package_when_name_is_empty(self) -> None:
        with pytest.raises(ValidationError, match='name must not be empty'):
            PackagePayload(name='', blurb=None, versions=[VersionPayload(**_module_version())])

    def test_should_reject_package_when_name_is_whitespace_only(self) -> None:
        with pytest.raises(ValidationError, match='name must not be empty'):
            PackagePayload(name='   ', blurb=None, versions=[VersionPayload(**_module_version())])

    def test_should_accept_package_when_name_is_non_empty(self) -> None:
        package = PackagePayload(
            name='example', blurb=None, versions=[VersionPayload(**_module_version())]
        )

        assert package.name == 'example'


class TestPackagePayloadVersionUniqueness:
    def test_should_reject_package_when_versions_have_duplicate_version_strings(self) -> None:
        duplicated = [
            VersionPayload(**_module_version(version='1.2.3')),
            VersionPayload(**_container_version(version='1.2.3')),
        ]

        with pytest.raises(ValidationError, match='duplicate version'):
            PackagePayload(name='example', blurb=None, versions=duplicated)

    def test_should_accept_package_when_versions_have_distinct_version_strings(self) -> None:
        distinct = [
            VersionPayload(**_module_version(version='1.2.3')),
            VersionPayload(**_container_version(version='2.0.0')),
        ]

        package = PackagePayload(name='example', blurb=None, versions=distinct)

        assert len(package.versions) == 2


class TestExtraFieldsForbidden:
    # NOTE: these calls pass a kwarg no field declares, purely to exercise the
    # runtime `extra='forbid'` behaviour under test; mypy is right that no
    # such parameter exists statically, so each gets a scoped ignore rather
    # than loosening the model's real signature.
    def test_should_reject_unknown_field_on_manpage_payload(self) -> None:
        with pytest.raises(ValidationError):
            ManPagePayload(name='ls', section=1, roff='.TH LS 1', extra_field='nope')  # type: ignore[call-arg]

    def test_should_reject_unknown_field_on_binary_payload(self) -> None:
        with pytest.raises(ValidationError):
            BinaryPayload(name='ls', path='/usr/bin/ls', extra_field='nope')  # type: ignore[call-arg]

    def test_should_reject_unknown_field_on_version_payload(self) -> None:
        with pytest.raises(ValidationError):
            VersionPayload(**_module_version(extra_field='nope'))

    def test_should_reject_unknown_field_on_package_payload(self) -> None:
        with pytest.raises(ValidationError):
            PackagePayload(
                name='example',
                blurb=None,
                versions=[VersionPayload(**_module_version())],
                extra_field='nope',  # type: ignore[call-arg]
            )

    def test_should_reject_unknown_field_on_snapshot_open(self) -> None:
        with pytest.raises(ValidationError):
            SnapshotOpen(
                root='/cvmfs/soft.ilifu.ac.za/modules',
                kind='module',
                scanned_at=SCANNED_AT,
                collector_version='0.1.0',
                extra_field='nope',  # type: ignore[call-arg]
            )


class TestModelsAreFrozen:
    def test_should_reject_mutation_when_version_payload_is_frozen(self) -> None:
        version = VersionPayload(**_module_version())

        with pytest.raises(ValidationError):
            version.version = '9.9.9'

    def test_should_reject_mutation_when_package_payload_is_frozen(self) -> None:
        package = PackagePayload(
            name='example', blurb=None, versions=[VersionPayload(**_module_version())]
        )

        with pytest.raises(ValidationError):
            package.name = 'renamed'


class TestSnapshotOpenKind:
    def test_should_reject_snapshot_open_when_kind_is_not_module_or_container(self) -> None:
        with pytest.raises(ValidationError):
            SnapshotOpen(
                root='/cvmfs/soft.ilifu.ac.za/modules',
                kind='wat',  # type: ignore[arg-type]  # NOTE: deliberately invalid, under test.
                scanned_at=SCANNED_AT,
                collector_version='0.1.0',
            )

    @pytest.mark.parametrize('kind', ['module', 'container'])
    def test_should_accept_snapshot_open_when_kind_is_valid(
        self, kind: Literal['module', 'container']
    ) -> None:
        snapshot_open = SnapshotOpen(
            root='/cvmfs/soft.ilifu.ac.za/modules',
            kind=kind,
            scanned_at=SCANNED_AT,
            collector_version='0.1.0',
        )

        assert snapshot_open.kind == kind


class TestRoundTripThroughJson:
    def test_should_round_trip_snapshot_open_through_json(self) -> None:
        original = SnapshotOpen(
            root='/cvmfs/soft.ilifu.ac.za/modules',
            kind='module',
            scanned_at=SCANNED_AT,
            collector_version='0.1.0',
        )

        restored = SnapshotOpen.model_validate(json.loads(original.model_dump_json()))

        assert restored == original

    def test_should_round_trip_package_payload_through_json(self) -> None:
        original = PackagePayload(
            name='example',
            blurb='An example package.',
            versions=[
                VersionPayload(
                    **_module_version(
                        binaries=[BinaryPayload(name='example', path='/example/1.2.3/bin/example')],
                        manpages=[ManPagePayload(name='example', section=1, roff='.TH EXAMPLE 1')],
                    )
                )
            ],
        )

        restored = PackagePayload.model_validate(json.loads(original.model_dump_json()))

        assert restored == original
        assert restored.versions[0].env['PATH'] == ['/example/1.2.3/bin']

    def test_should_round_trip_snapshot_opened_through_json(self) -> None:
        original = SnapshotOpened(snapshot_id=42)

        restored = SnapshotOpened.model_validate(json.loads(original.model_dump_json()))

        assert restored == original

    def test_should_round_trip_snapshot_batch_through_json(self) -> None:
        original = SnapshotBatch(
            batch_index=3,
            packages=[
                PackagePayload(
                    name='example', blurb=None, versions=[VersionPayload(**_module_version())]
                )
            ],
        )

        restored = SnapshotBatch.model_validate(json.loads(original.model_dump_json()))

        assert restored == original

    def test_should_round_trip_snapshot_complete_through_json(self) -> None:
        original = SnapshotComplete(package_count=1400)

        restored = SnapshotComplete.model_validate(json.loads(original.model_dump_json()))

        assert restored == original

    def test_should_round_trip_snapshot_result_through_json(self) -> None:
        original = SnapshotResult(added=10, updated=5, removed=1)

        restored = SnapshotResult.model_validate(json.loads(original.model_dump_json()))

        assert restored == original

    def test_should_round_trip_snapshot_accepted_through_json(self) -> None:
        original = SnapshotAccepted(snapshot_id=42)

        restored = SnapshotAccepted.model_validate(json.loads(original.model_dump_json()))

        assert restored == original
        assert restored.status == 'accepted'


class TestCompletionResponseIsDistinctFromTheApplyResult:
    """`/complete` acknowledges; it does not report counts.

    These two models were once conflated — the server replied with the
    acknowledgement while the collector parsed a `SnapshotResult` — so each
    is pinned here to refuse the other's payload outright rather than
    silently coercing it.
    """

    def test_should_reject_a_snapshot_result_body_when_parsed_as_accepted(self) -> None:
        with pytest.raises(ValidationError):
            SnapshotAccepted.model_validate({'added': 1, 'updated': 0, 'removed': 0})

    def test_should_reject_an_accepted_body_when_parsed_as_a_snapshot_result(self) -> None:
        with pytest.raises(ValidationError):
            SnapshotResult.model_validate({'snapshot_id': 1, 'status': 'accepted'})

    def test_should_reject_a_status_other_than_accepted(self) -> None:
        with pytest.raises(ValidationError):
            SnapshotAccepted.model_validate({'snapshot_id': 1, 'status': 'applied'})


class TestEnvIsMultiValued:
    def test_should_accept_multiple_path_entries_for_a_single_env_var(self) -> None:
        version = VersionPayload(
            **_module_version(env={'PATH': ['/opt/example/bin', '/opt/example/sbin']})
        )

        assert version.env['PATH'] == ['/opt/example/bin', '/opt/example/sbin']

    def test_should_accept_single_element_list_for_single_valued_env_var(self) -> None:
        version = VersionPayload(**_module_version(env={'EXAMPLE_HOME': ['/opt/example']}))

        assert version.env['EXAMPLE_HOME'] == ['/opt/example']
