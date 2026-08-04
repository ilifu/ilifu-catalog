"""Tests for scanning a container root.

Every apptainer interaction goes through `FakeContainerRuntime`, so none of
this requires apptainer to be installed. `.sif` files are real files under
`tmp_path` (their bytes are hashed for the digest), which is the only
filesystem behaviour containers.py itself performs — everything "inside" the
image is a canned response.
"""

import hashlib
import logging
import os
import subprocess
from collections.abc import Mapping
from pathlib import Path

import pytest

from ilifu_collector.containers import (
    ContainerRootNotFoundError,
    executables_find_command,
    manpages_find_command,
    scan_container_root,
)
from ilifu_collector.libraries import python_metadata_find_command, r_metadata_find_command
from ilifu_collector.runtime import (
    ApptainerNotAvailableError,
    ContainerRuntime,
    FakeContainerRuntime,
)
from ilifu_contracts.snapshot import PackagePayload, VersionPayload


def _sha256_digest(data: bytes) -> str:
    return f'sha256:{hashlib.sha256(data).hexdigest()}'


def _scan(
    root: Path,
    runtime: ContainerRuntime,
    previous_versions: Mapping[str, VersionPayload] | None = None,
) -> list[PackagePayload]:
    """The scanned packages alone — most tests assert on payload shape only.

    Tests about degradation and the cache use `scan_container_root` directly
    for the full `ContainerScanResult`.
    """
    return scan_container_root(root, runtime, previous_versions=previous_versions).packages


def test_should_raise_when_root_does_not_exist(tmp_path: Path) -> None:
    with pytest.raises(ContainerRootNotFoundError, match='does not exist'):
        _scan(tmp_path / 'nonexistent', FakeContainerRuntime({}))


def test_should_return_empty_list_when_root_has_no_package_directories(tmp_path: Path) -> None:
    assert _scan(tmp_path, FakeContainerRuntime({})) == []


def test_should_ignore_a_package_directory_with_no_sif_files(tmp_path: Path) -> None:
    (tmp_path / 'blast' / 'notes.txt').parent.mkdir(parents=True)
    (tmp_path / 'blast' / 'notes.txt').write_text('hello\n')

    assert _scan(tmp_path, FakeContainerRuntime({})) == []


def test_should_scan_an_image_for_path_binaries_and_manpages(tmp_path: Path) -> None:
    image_path = tmp_path / 'blast' / '2.15.0.sif'
    image_path.parent.mkdir(parents=True)
    image_path.write_bytes(b'fake sif contents')

    runtime = FakeContainerRuntime(
        {
            (str(image_path), ('sh', '-c', 'echo $PATH')): '/usr/local/bin:/usr/bin\n',
            (str(image_path), ('sh', '-c', 'echo $MANPATH')): '/usr/local/share/man\n',
            (str(image_path), executables_find_command('/usr/local/bin')): (
                '/usr/local/bin/blastn\n/usr/local/bin/blastp\n'
            ),
            (str(image_path), executables_find_command('/usr/bin')): '',
            (str(image_path), manpages_find_command('/usr/local/share/man')): (
                '/usr/local/share/man/man1/blastn.1\n/usr/local/share/man/man1/blastp.1.gz\n'
            ),
            (
                str(image_path),
                ('cat', '/usr/local/share/man/man1/blastn.1'),
            ): '.TH BLASTN 1\nplain\n',
            (
                str(image_path),
                ('zcat', '/usr/local/share/man/man1/blastp.1.gz'),
            ): '.TH BLASTP 1\ngz\n',
        }
    )

    packages = _scan(tmp_path, runtime)

    assert len(packages) == 1
    package = packages[0]
    assert package.name == 'blast'
    version = package.versions[0]
    assert version.version == '2.15.0'
    assert version.image_path == str(image_path)
    assert version.image_digest == _sha256_digest(b'fake sif contents')
    assert version.env['PATH'] == ['/usr/local/bin', '/usr/bin']
    assert version.env['MANPATH'] == ['/usr/local/share/man']
    assert {binary.name for binary in version.binaries} == {'blastn', 'blastp'}
    manpages = {page.name: page for page in version.manpages}
    assert manpages['blastn'].roff == '.TH BLASTN 1\nplain\n'
    assert manpages['blastp'].roff == '.TH BLASTP 1\ngz\n'


def test_should_reuse_the_previous_version_and_skip_the_runtime_when_digest_is_unchanged(
    tmp_path: Path,
) -> None:
    image_path = tmp_path / 'blast' / '2.15.0.sif'
    image_path.parent.mkdir(parents=True)
    image_path.write_bytes(b'unchanged contents')
    digest = _sha256_digest(b'unchanged contents')

    previous_version = VersionPayload(
        version='2.15.0',
        image_path=str(image_path),
        image_digest=digest,
        env={'PATH': ['/usr/local/bin']},
    )

    # NOTE: an empty response map means *any* runtime call would raise
    # ContainerExecutionError — this is how the test proves the runtime was
    # never invoked, rather than merely asserting the returned payload.
    runtime = FakeContainerRuntime({})

    packages = _scan(tmp_path, runtime, previous_versions={str(image_path): previous_version})

    assert packages[0].versions[0] is previous_version


def test_should_rescan_when_the_digest_has_changed_since_the_previous_version(
    tmp_path: Path,
) -> None:
    image_path = tmp_path / 'blast' / '2.15.0.sif'
    image_path.parent.mkdir(parents=True)
    image_path.write_bytes(b'new contents')

    previous_version = VersionPayload(
        version='2.15.0', image_path=str(image_path), image_digest='sha256:stale', env={}
    )
    runtime = FakeContainerRuntime(
        {
            (str(image_path), ('sh', '-c', 'echo $PATH')): '',
            (str(image_path), ('sh', '-c', 'echo $MANPATH')): '',
        }
    )

    packages = _scan(tmp_path, runtime, previous_versions={str(image_path): previous_version})

    version = packages[0].versions[0]
    assert version.image_digest == _sha256_digest(b'new contents')
    assert version is not previous_version


def test_should_group_multiple_images_under_the_same_package_sorted_by_version(
    tmp_path: Path,
) -> None:
    for version_name in ('2.15.0', '2.13.0'):
        image_path = tmp_path / 'blast' / f'{version_name}.sif'
        image_path.parent.mkdir(parents=True, exist_ok=True)
        image_path.write_bytes(version_name.encode())

    runtime = FakeContainerRuntime(
        {
            key: ''
            for image_path in (tmp_path / 'blast').glob('*.sif')
            for key in (
                (str(image_path), ('sh', '-c', 'echo $PATH')),
                (str(image_path), ('sh', '-c', 'echo $MANPATH')),
            )
        }
    )

    packages = _scan(tmp_path, runtime)

    assert [version.version for version in packages[0].versions] == ['2.13.0', '2.15.0']


def test_should_return_packages_sorted_by_name(tmp_path: Path) -> None:
    responses: dict[tuple[str, tuple[str, ...]], str] = {}
    for package_name in ('samtools', 'blast'):
        image_path = tmp_path / package_name / '1.0.sif'
        image_path.parent.mkdir(parents=True)
        image_path.write_bytes(package_name.encode())
        responses[(str(image_path), ('sh', '-c', 'echo $PATH'))] = ''
        responses[(str(image_path), ('sh', '-c', 'echo $MANPATH'))] = ''

    packages = _scan(tmp_path, FakeContainerRuntime(responses))

    assert [package.name for package in packages] == ['blast', 'samtools']


def _env_probes(image_path: Path) -> dict[tuple[str, tuple[str, ...]], str]:
    """The two env probes every entered image answers; empty means no dirs."""
    return {
        (str(image_path), ('sh', '-c', 'echo $PATH')): '',
        (str(image_path), ('sh', '-c', 'echo $MANPATH')): '',
    }


def _write_image(path: Path, data: bytes = b'contents') -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def test_should_discover_an_image_nested_below_a_package_directory(tmp_path: Path) -> None:
    image_path = _write_image(tmp_path / 'bio' / 'blast' / '2.15.0.sif')

    packages = _scan(tmp_path, FakeContainerRuntime(_env_probes(image_path)))

    assert [(package.name, package.versions[0].version) for package in packages] == [
        ('blast', '2.15.0')
    ]


def test_should_discover_an_image_nested_three_levels_below_the_root(tmp_path: Path) -> None:
    image_path = _write_image(tmp_path / 'a' / 'b' / 'samtools' / '1.19.sif')

    packages = _scan(tmp_path, FakeContainerRuntime(_env_probes(image_path)))

    assert [(package.name, package.versions[0].version) for package in packages] == [
        ('samtools', '1.19')
    ]


def test_should_name_a_root_level_image_after_its_own_stem(tmp_path: Path) -> None:
    image_path = _write_image(tmp_path / 'blast.sif')

    packages = _scan(tmp_path, FakeContainerRuntime(_env_probes(image_path)))

    assert [(package.name, package.versions[0].version) for package in packages] == [
        ('blast', 'blast')
    ]


def test_should_merge_versions_when_two_subtrees_share_a_package_directory_name(
    tmp_path: Path,
) -> None:
    old = _write_image(tmp_path / 'old' / 'blast' / '2.13.0.sif', b'old bytes')
    new = _write_image(tmp_path / 'new' / 'blast' / '2.15.0.sif', b'new bytes')

    packages = _scan(tmp_path, FakeContainerRuntime({**_env_probes(old), **_env_probes(new)}))

    assert len(packages) == 1
    assert packages[0].name == 'blast'
    assert [version.version for version in packages[0].versions] == ['2.13.0', '2.15.0']


def test_should_keep_the_first_image_in_walk_order_when_a_package_and_version_collide(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The snapshot contract refuses duplicate (package, version) outright,
    so an un-deduplicated collision aborts the whole root's scan. First over
    the path-sorted walk wins — the same rule `libraries.py` applies — so
    the same tree resolves the same way every scan."""
    winner = _write_image(tmp_path / 'a' / 'blast' / '2.15.0.sif', b'winner bytes')
    _write_image(tmp_path / 'z' / 'blast' / '2.15.0.sif', b'loser bytes')

    with caplog.at_level(logging.WARNING):
        packages = _scan(tmp_path, FakeContainerRuntime(_env_probes(winner)))

    assert len(packages) == 1
    (version,) = packages[0].versions
    assert version.image_path == str(winner)
    assert 'duplicate container image' in caplog.text


def test_should_not_enter_the_losing_image_when_a_package_and_version_collide(
    tmp_path: Path,
) -> None:
    winner = _write_image(tmp_path / 'a' / 'blast' / '2.15.0.sif', b'winner bytes')
    _write_image(tmp_path / 'z' / 'blast' / '2.15.0.sif', b'loser bytes')

    # NOTE: only the winner has responses configured, so any runtime call
    # against the loser would raise ContainerExecutionError — the scan
    # completing at all proves the loser was never entered.
    packages = _scan(tmp_path, FakeContainerRuntime(_env_probes(winner)))

    assert packages[0].versions[0].image_digest == _sha256_digest(b'winner bytes')


def test_should_return_packages_sorted_by_name_when_discovered_out_of_walk_order(
    tmp_path: Path,
) -> None:
    late = _write_image(tmp_path / 'z' / 'blast' / '1.0.sif', b'z blast')
    early = _write_image(tmp_path / 'a' / 'samtools' / '1.19.sif', b'a samtools')

    packages = _scan(tmp_path, FakeContainerRuntime({**_env_probes(late), **_env_probes(early)}))

    assert [package.name for package in packages] == ['blast', 'samtools']


def test_should_sort_versions_by_version_string_when_one_is_a_prefix_of_another(
    tmp_path: Path,
) -> None:
    """Pins the sort key as the version *stem*: by filename, `1.0.1.sif`
    sorts before `1.0.sif` ('1' < 's'), which is what the old walk did."""
    short = _write_image(tmp_path / 'blast' / '1.0.sif', b'short')
    longer = _write_image(tmp_path / 'blast' / '1.0.1.sif', b'longer')

    packages = _scan(tmp_path, FakeContainerRuntime({**_env_probes(short), **_env_probes(longer)}))

    assert [version.version for version in packages[0].versions] == ['1.0', '1.0.1']


def test_should_skip_only_the_unreadable_subtree_when_a_package_directory_cannot_be_listed(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_image(tmp_path / 'locked' / 'hidden' / '1.0.sif', b'hidden')
    visible = _write_image(tmp_path / 'open' / 'blast' / '2.15.0.sif', b'visible')
    real_glob = Path.glob

    def _glob_unless_locked(self: Path, pattern: str) -> object:
        if self.name == 'locked':
            raise PermissionError(f'permission denied: {self}')
        return real_glob(self, pattern)

    monkeypatch.setattr(Path, 'glob', _glob_unless_locked)

    with caplog.at_level(logging.WARNING):
        packages = _scan(tmp_path, FakeContainerRuntime(_env_probes(visible)))

    assert [package.name for package in packages] == ['blast']
    assert 'could not list' in caplog.text


def test_should_not_descend_into_a_directory_symlink_that_duplicates_a_package(
    tmp_path: Path,
) -> None:
    image_path = _write_image(tmp_path / 'blast' / '2.15.0.sif')
    os.symlink(tmp_path / 'blast', tmp_path / 'latest')

    packages = _scan(tmp_path, FakeContainerRuntime(_env_probes(image_path)))

    assert [package.name for package in packages] == ['blast']


def test_should_skip_a_squashfs_image_when_discovery_sniffs_its_magic(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A legacy Singularity image (squashfs, the 2.4+ default) renamed to
    `.sif` makes apptainer convert it to a sandbox under /tmp on every exec —
    36 minutes of CPU and a permission-denied FATAL, measured in production.
    Sniffed and skipped at discovery instead."""
    _write_image(tmp_path / 'legacy' / '1.0.sif', b'hsqs' + b'\x00' * 64)

    with caplog.at_level(logging.WARNING):
        packages = _scan(tmp_path, FakeContainerRuntime({}))

    assert packages == []
    assert 'legacy Singularity image' in caplog.text


def test_should_skip_an_ext_filesystem_image_when_discovery_sniffs_its_magic(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The other legacy shape: a raw ext2/3 filesystem image (Singularity
    2.x's original format). Magic 0xEF53 at superblock offset 1080."""
    _write_image(tmp_path / 'older' / '0.9.sif', b'\x00' * 1080 + b'\x53\xef' + b'\x00' * 8)

    with caplog.at_level(logging.WARNING):
        packages = _scan(tmp_path, FakeContainerRuntime({}))

    assert packages == []
    assert 'legacy Singularity image' in caplog.text


def test_should_scan_a_sif_whose_descriptor_bytes_collide_with_the_ext_magic(
    tmp_path: Path,
) -> None:
    """A real SIF is a SIF, whatever sits at offset 1080.

    SIF carries UUIDs, timestamps and free-form descriptor names in the range
    the ext-superblock sniff reads, so a valid image can legitimately hold
    0x53 0xEF at offset 1080 (~1 in 65536 of them will). The SIF magic at
    offset 32 is checked first, so such an image is scanned, not silently
    removed from the catalogue as 'legacy'.
    """
    sif_header = b'#!/usr/bin/env run-singularity\n\x00' + b'SIF_MAGIC'
    collision = sif_header + b'\x00' * (1080 - len(sif_header)) + b'\x53\xef' + b'\x00' * 8
    image_path = _write_image(tmp_path / 'blast' / '2.15.0.sif', collision)

    packages = _scan(tmp_path, FakeContainerRuntime(_env_probes(image_path)))

    assert [package.name for package in packages] == ['blast']


def test_should_scan_the_other_images_when_one_is_a_legacy_format(tmp_path: Path) -> None:
    _write_image(tmp_path / 'blast' / 'legacy.sif', b'hsqs' + b'\x00' * 64)
    good = _write_image(tmp_path / 'blast' / '2.15.0.sif', b'a real image')

    packages = _scan(tmp_path, FakeContainerRuntime(_env_probes(good)))

    assert [version.version for version in packages[0].versions] == ['2.15.0']


def test_should_warn_and_skip_an_image_that_cannot_be_sniffed(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file that vanishes (or turns unreadable) between the walk and the
    sniff costs itself, never the scan."""
    _write_image(tmp_path / 'gone' / '1.0.sif')
    survivor = _write_image(tmp_path / 'blast' / '2.15.0.sif')
    real_open = Path.open

    def _open_unless_gone(self: Path, *args: object, **kwargs: object) -> object:
        if 'gone' in self.parts:
            raise PermissionError(f'permission denied: {self}')
        return real_open(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, 'open', _open_unless_gone)

    with caplog.at_level(logging.WARNING):
        packages = _scan(tmp_path, FakeContainerRuntime(_env_probes(survivor)))

    assert [package.name for package in packages] == ['blast']
    assert 'could not read container image' in caplog.text


def test_should_record_an_image_with_no_listings_when_its_probes_fail(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """One broken image must cost its own listings, never the root's scan.

    Production shape: apptainer exits FATAL on an image it cannot enter, the
    unwrapped \\$PATH probe raised, and the whole scan died with exit 1 —
    every other image on the root went unreported. The image is real (it has
    a digest); what is unavailable is its contents, so it is recorded with
    empty listings rather than dropped — dropping would remove it from the
    catalogue under full-snapshot semantics.
    """
    _write_image(tmp_path / 'broken' / '1.0.sif', b'enterable by nothing')

    with caplog.at_level(logging.WARNING):
        packages = _scan(tmp_path, FakeContainerRuntime({}))

    (version,) = packages[0].versions
    assert version.image_digest == _sha256_digest(b'enterable by nothing')
    assert version.env == {}
    assert version.binaries == []
    assert version.manpages == []
    assert 'could not probe' in caplog.text


def test_should_scan_the_other_images_when_one_images_probes_fail(tmp_path: Path) -> None:
    _write_image(tmp_path / 'broken' / '1.0.sif', b'enterable by nothing')
    good = _write_image(tmp_path / 'blast' / '2.15.0.sif', b'fine')

    packages = _scan(tmp_path, FakeContainerRuntime(_env_probes(good)))

    assert [package.name for package in packages] == ['blast', 'broken']
    assert packages[0].versions[0].image_digest == _sha256_digest(b'fine')
    assert packages[1].versions[0].binaries == []


def test_should_skip_an_image_whose_bytes_vanish_before_hashing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sniffed fine, then unreadable at hashing (a deploy replacing images
    mid-scan): the image is skipped — with no digest there is nothing
    truthful to record — and its package vanishes with it when empty."""
    _write_image(tmp_path / 'flaky' / '1.0.sif')
    survivor = _write_image(tmp_path / 'blast' / '2.15.0.sif')
    real_open = Path.open
    calls = {'count': 0}

    def _open_second_read_fails(self: Path, *args: object, **kwargs: object) -> object:
        if 'flaky' in self.parts:
            calls['count'] += 1
            if calls['count'] > 1:
                raise FileNotFoundError(f'vanished: {self}')
        return real_open(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, 'open', _open_second_read_fails)

    with caplog.at_level(logging.WARNING):
        packages = _scan(tmp_path, FakeContainerRuntime(_env_probes(survivor)))

    assert [package.name for package in packages] == ['blast']
    assert 'could not read container image' in caplog.text


def test_should_ignore_a_directory_named_like_an_image(tmp_path: Path) -> None:
    """A directory called `broken.sif` used to reach _compute_digest and
    crash the scan with IsADirectoryError."""
    (tmp_path / 'pkg' / 'broken.sif').mkdir(parents=True)

    assert _scan(tmp_path, FakeContainerRuntime({})) == []


def test_should_log_and_return_no_binaries_when_listing_a_path_directory_fails(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    image_path = tmp_path / 'blast' / '2.15.0.sif'
    image_path.parent.mkdir(parents=True)
    image_path.write_bytes(b'contents')

    runtime = FakeContainerRuntime(
        {
            (str(image_path), ('sh', '-c', 'echo $PATH')): '/usr/local/bin\n',
            (str(image_path), ('sh', '-c', 'echo $MANPATH')): '',
            # deliberately no response configured for the `find` on
            # /usr/local/bin, so FakeContainerRuntime raises
        }
    )

    with caplog.at_level(logging.WARNING):
        packages = _scan(tmp_path, runtime)

    assert packages[0].versions[0].binaries == []
    assert 'could not list' in caplog.text


def test_should_log_and_return_no_manpages_when_listing_a_manpath_directory_fails(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    image_path = tmp_path / 'blast' / '2.15.0.sif'
    image_path.parent.mkdir(parents=True)
    image_path.write_bytes(b'contents')

    runtime = FakeContainerRuntime(
        {
            (str(image_path), ('sh', '-c', 'echo $PATH')): '',
            (str(image_path), ('sh', '-c', 'echo $MANPATH')): '/usr/share/man\n',
        }
    )

    with caplog.at_level(logging.WARNING):
        packages = _scan(tmp_path, runtime)

    assert packages[0].versions[0].manpages == []
    assert 'could not list man pages' in caplog.text


def test_should_log_and_skip_a_manpage_whose_filename_is_unrecognised(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    image_path = tmp_path / 'blast' / '2.15.0.sif'
    image_path.parent.mkdir(parents=True)
    image_path.write_bytes(b'contents')

    runtime = FakeContainerRuntime(
        {
            (str(image_path), ('sh', '-c', 'echo $PATH')): '',
            (str(image_path), ('sh', '-c', 'echo $MANPATH')): '/usr/share/man\n',
            (str(image_path), manpages_find_command('/usr/share/man')): (
                '/usr/share/man/man1/README\n/usr/share/man/notaman/foo.1\n'
            ),
        }
    )

    with caplog.at_level(logging.WARNING):
        packages = _scan(tmp_path, runtime)

    assert packages[0].versions[0].manpages == []
    assert 'unparseable man page filename' in caplog.text


def test_should_log_and_skip_a_manpage_that_fails_to_read(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    image_path = tmp_path / 'blast' / '2.15.0.sif'
    image_path.parent.mkdir(parents=True)
    image_path.write_bytes(b'contents')

    runtime = FakeContainerRuntime(
        {
            (str(image_path), ('sh', '-c', 'echo $PATH')): '',
            (str(image_path), ('sh', '-c', 'echo $MANPATH')): '/usr/share/man\n',
            (str(image_path), manpages_find_command('/usr/share/man')): (
                '/usr/share/man/man1/blastn.1\n'
            ),
            # deliberately no `cat` response configured, so reading fails
        }
    )

    with caplog.at_level(logging.WARNING):
        packages = _scan(tmp_path, runtime)

    assert packages[0].versions[0].manpages == []
    assert 'could not read man page' in caplog.text


def test_should_return_no_env_entries_when_path_and_manpath_are_both_empty(tmp_path: Path) -> None:
    image_path = tmp_path / 'blast' / '2.15.0.sif'
    image_path.parent.mkdir(parents=True)
    image_path.write_bytes(b'contents')

    runtime = FakeContainerRuntime(
        {
            (str(image_path), ('sh', '-c', 'echo $PATH')): '   \n',
            (str(image_path), ('sh', '-c', 'echo $MANPATH')): '',
        }
    )

    packages = _scan(tmp_path, runtime)

    assert packages[0].versions[0].env == {}


# --------------------------------------------------------------------------
# libraries inside the image
# --------------------------------------------------------------------------

_DPLYR_TEXT = 'Package: dplyr\nVersion: 1.1.4\n'
_AIOHTTP_TEXT = 'Name: aiohttp\nVersion: 3.13.2\n'


class _RecordingRuntime:
    """A FakeContainerRuntime that also records every command it was asked.

    A fake that answers identically no matter how often it is asked cannot
    prove *how many* times, or *whether*, it was asked — and several library
    tests are about exactly that.
    """

    def __init__(self, responses: dict[tuple[str, tuple[str, ...]], str]) -> None:
        self._fake = FakeContainerRuntime(responses)
        self.commands: list[tuple[str, tuple[str, ...]]] = []

    def exec_capture(self, image_path: Path, command: tuple[str, ...]) -> str:
        self.commands.append((str(image_path), tuple(command)))
        return self._fake.exec_capture(image_path, command)


def _library_probes(
    image_path: Path, path_value: str = '/usr/local/bin\n'
) -> dict[tuple[str, tuple[str, ...]], str]:
    """Probes for a library-scan test: a PATH naming one prefix, no MANPATH,
    and an empty binaries listing so only the library commands need canning."""
    path_dirs = [entry for entry in path_value.strip().split(':') if entry]
    responses = {
        (str(image_path), ('sh', '-c', 'echo $PATH')): path_value,
        (str(image_path), ('sh', '-c', 'echo $MANPATH')): '',
    }
    for directory in path_dirs:
        responses[(str(image_path), executables_find_command(directory))] = ''
    return responses


def _library_finds(
    image_path: Path, prefix: str, r_listing: str = '', python_listing: str = ''
) -> dict[tuple[str, tuple[str, ...]], str]:
    return {
        (str(image_path), r_metadata_find_command(prefix)): r_listing,
        (str(image_path), python_metadata_find_command(prefix)): python_listing,
    }


def test_should_read_r_libraries_from_the_image_when_path_names_a_prefix(
    tmp_path: Path,
) -> None:
    image = _write_image(tmp_path / 'rstudio' / '4.4.1.sif')
    description = '/usr/local/lib/R/site-library/dplyr/DESCRIPTION'
    runtime = FakeContainerRuntime(
        {
            **_library_probes(image),
            **_library_finds(image, '/usr/local', r_listing=f'{description}\n'),
            (str(image), ('cat', description)): _DPLYR_TEXT,
        }
    )

    packages = _scan(tmp_path, runtime)

    (library,) = packages[0].versions[0].libraries
    assert (library.ecosystem, library.name, library.version) == ('r', 'dplyr', '1.1.4')


def test_should_read_python_distributions_from_the_image_when_path_names_a_prefix(
    tmp_path: Path,
) -> None:
    image = _write_image(tmp_path / 'python-ml' / '2.0.sif')
    metadata = '/usr/local/lib/python3.13/site-packages/aiohttp-3.13.2.dist-info/METADATA'
    runtime = FakeContainerRuntime(
        {
            **_library_probes(image),
            **_library_finds(image, '/usr/local', python_listing=f'{metadata}\n'),
            (str(image), ('cat', metadata)): _AIOHTTP_TEXT,
        }
    )

    packages = _scan(tmp_path, runtime)

    (library,) = packages[0].versions[0].libraries
    assert (library.ecosystem, library.name, library.version) == (
        'python',
        'aiohttp',
        '3.13.2',
    )


def test_should_read_a_distribution_from_an_egg_info_directory_inside_the_image(
    tmp_path: Path,
) -> None:
    image = _write_image(tmp_path / 'python-ml' / '2.0.sif')
    pkg_info = '/usr/local/lib/python3.13/site-packages/legacy.egg-info/PKG-INFO'
    runtime = FakeContainerRuntime(
        {
            **_library_probes(image),
            **_library_finds(image, '/usr/local', python_listing=f'{pkg_info}\n'),
            (str(image), ('cat', pkg_info)): 'Name: legacy\nVersion: 0.9\n',
        }
    )

    packages = _scan(tmp_path, runtime)

    assert packages[0].versions[0].libraries[0].name == 'legacy'


def test_should_read_a_distribution_from_a_flat_egg_info_file_inside_the_image(
    tmp_path: Path,
) -> None:
    image = _write_image(tmp_path / 'python-ml' / '2.0.sif')
    flat = '/usr/local/lib/python3.13/site-packages/flat.egg-info'
    runtime = FakeContainerRuntime(
        {
            **_library_probes(image),
            **_library_finds(image, '/usr/local', python_listing=f'{flat}\n'),
            (str(image), ('cat', flat)): 'Name: flat\nVersion: 0.1\n',
        }
    )

    packages = _scan(tmp_path, runtime)

    assert packages[0].versions[0].libraries[0].name == 'flat'


def test_should_read_a_distribution_from_dist_packages_inside_the_image(tmp_path: Path) -> None:
    """Debian renames site-packages; Debian-based images are the common case."""
    image = _write_image(tmp_path / 'python-ml' / '2.0.sif')
    metadata = '/usr/lib/python3/dist-packages/numpy-1.26.4.dist-info/METADATA'
    runtime = FakeContainerRuntime(
        {
            **_library_probes(image, path_value='/usr/bin\n'),
            **_library_finds(image, '/usr', python_listing=f'{metadata}\n'),
            (str(image), ('cat', metadata)): 'Name: numpy\nVersion: 1.26.4\n',
        }
    )

    packages = _scan(tmp_path, runtime)

    assert packages[0].versions[0].libraries[0].name == 'numpy'


def test_should_prefer_site_library_over_library_when_the_image_carries_both(
    tmp_path: Path,
) -> None:
    """find lists in readdir order — `library` may come first — but R loads
    site-library's copy, so that is the version the catalogue must show."""
    image = _write_image(tmp_path / 'rstudio' / '4.4.1.sif')
    bundled = '/usr/local/lib/R/library/dplyr/DESCRIPTION'
    site = '/usr/local/lib/R/site-library/dplyr/DESCRIPTION'
    runtime = FakeContainerRuntime(
        {
            **_library_probes(image),
            **_library_finds(image, '/usr/local', r_listing=f'{bundled}\n{site}\n'),
            (str(image), ('cat', bundled)): 'Package: dplyr\nVersion: 0.8.0\n',
            (str(image), ('cat', site)): _DPLYR_TEXT,
        }
    )

    packages = _scan(tmp_path, runtime)

    (library,) = packages[0].versions[0].libraries
    assert library.version == '1.1.4'


def test_should_report_one_entry_when_two_prefixes_carry_the_same_distribution(
    tmp_path: Path,
) -> None:
    """PATH order is the precedence order: conda's numpy is what the image's
    `python` imports, so it beats the distro's."""
    image = _write_image(tmp_path / 'python-ml' / '2.0.sif')
    conda = '/opt/conda/lib/python3.12/site-packages/numpy-2.1.0.dist-info/METADATA'
    distro = '/usr/lib/python3/dist-packages/numpy-1.26.4.dist-info/METADATA'
    runtime = FakeContainerRuntime(
        {
            **_library_probes(image, path_value='/opt/conda/bin:/usr/bin\n'),
            **_library_finds(image, '/opt/conda', python_listing=f'{conda}\n'),
            **_library_finds(image, '/usr', python_listing=f'{distro}\n'),
            (str(image), ('cat', conda)): 'Name: numpy\nVersion: 2.1.0\n',
            (str(image), ('cat', distro)): 'Name: numpy\nVersion: 1.26.4\n',
        }
    )

    packages = _scan(tmp_path, runtime)

    (library,) = packages[0].versions[0].libraries
    assert library.version == '2.1.0'


def test_should_treat_a_non_bin_path_entry_as_its_own_prefix(tmp_path: Path) -> None:
    """`modules._derive_prefix`'s documented fallback, mirrored: real installs
    (git-lfs, gocryptfs) drop executables at the top of their prefix, so a
    PATH entry that is not a bin directory *is* the prefix. Ignoring such
    entries scanned an image installing R under `/opt/tools/lib` as having
    no libraries at all — silently, on every rescan."""
    image = _write_image(tmp_path / 'tools' / '1.0.sif')
    description = '/opt/tools/lib/R/site-library/dplyr/DESCRIPTION'
    responses = {
        **_library_probes(image, path_value='/opt/tools\n'),
        **_library_finds(image, '/opt/tools', r_listing=f'{description}\n'),
        (str(image), ('cat', description)): _DPLYR_TEXT,
    }
    runtime = _RecordingRuntime(responses)

    packages = _scan(tmp_path, runtime)

    (library,) = packages[0].versions[0].libraries
    assert library.name == 'dplyr'
    assert r_metadata_find_command('/opt') not in [command for _, command in runtime.commands]


def test_should_probe_a_prefix_once_when_two_path_entries_share_it(tmp_path: Path) -> None:
    image = _write_image(tmp_path / 'tools' / '1.0.sif')
    responses = {
        **_library_probes(image, path_value='/usr/bin:/usr/sbin\n'),
        **_library_finds(image, '/usr'),
        (str(image), executables_find_command('/usr/sbin')): '',
    }
    runtime = _RecordingRuntime(responses)

    _scan(tmp_path, runtime)

    commands = [command for _, command in runtime.commands]
    assert commands.count(r_metadata_find_command('/usr')) == 1


def test_should_derive_a_prefix_from_an_sbin_entry_when_path_names_no_bin_directory(
    tmp_path: Path,
) -> None:
    """The same rule as modules.py's _BIN_DIR_NAMES: bin or sbin."""
    image = _write_image(tmp_path / 'tools' / '1.0.sif')
    responses = {
        (str(image), ('sh', '-c', 'echo $PATH')): '/usr/sbin\n',
        (str(image), ('sh', '-c', 'echo $MANPATH')): '',
        (str(image), executables_find_command('/usr/sbin')): '',
        **_library_finds(image, '/usr'),
    }
    runtime = _RecordingRuntime(responses)

    _scan(tmp_path, runtime)

    assert r_metadata_find_command('/usr') in [command for _, command in runtime.commands]


def test_should_log_and_report_no_libraries_when_the_r_find_fails(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    image = _write_image(tmp_path / 'rstudio' / '4.4.1.sif')
    responses = {
        **_library_probes(image),
        (str(image), python_metadata_find_command('/usr/local')): '',
        # deliberately no response for the R find
    }

    with caplog.at_level(logging.WARNING):
        packages = _scan(tmp_path, FakeContainerRuntime(responses))

    assert packages[0].versions[0].libraries == []
    assert 'could not list libraries' in caplog.text


def test_should_log_and_report_no_libraries_when_the_python_find_fails(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    image = _write_image(tmp_path / 'python-ml' / '2.0.sif')
    responses = {
        **_library_probes(image),
        (str(image), r_metadata_find_command('/usr/local')): '',
        # deliberately no response for the python find
    }

    with caplog.at_level(logging.WARNING):
        packages = _scan(tmp_path, FakeContainerRuntime(responses))

    assert packages[0].versions[0].libraries == []
    assert 'could not list libraries' in caplog.text


def test_should_log_and_skip_a_library_whose_metadata_cannot_be_read(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    image = _write_image(tmp_path / 'rstudio' / '4.4.1.sif')
    readable = '/usr/local/lib/R/site-library/dplyr/DESCRIPTION'
    unreadable = '/usr/local/lib/R/site-library/broken/DESCRIPTION'
    runtime = FakeContainerRuntime(
        {
            **_library_probes(image),
            **_library_finds(image, '/usr/local', r_listing=f'{readable}\n{unreadable}\n'),
            (str(image), ('cat', readable)): _DPLYR_TEXT,
            # deliberately no cat response for the unreadable one
        }
    )

    with caplog.at_level(logging.WARNING):
        packages = _scan(tmp_path, runtime)

    (library,) = packages[0].versions[0].libraries
    assert library.name == 'dplyr'
    assert 'could not read library metadata' in caplog.text


def test_should_log_and_skip_a_library_whose_metadata_is_incomplete(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    image = _write_image(tmp_path / 'rstudio' / '4.4.1.sif')
    complete = '/usr/local/lib/R/site-library/dplyr/DESCRIPTION'
    incomplete = '/usr/local/lib/R/site-library/broken/DESCRIPTION'
    runtime = FakeContainerRuntime(
        {
            **_library_probes(image),
            **_library_finds(image, '/usr/local', r_listing=f'{complete}\n{incomplete}\n'),
            (str(image), ('cat', complete)): _DPLYR_TEXT,
            (str(image), ('cat', incomplete)): 'Package: broken\n',
        }
    )

    with caplog.at_level(logging.WARNING):
        packages = _scan(tmp_path, runtime)

    (library,) = packages[0].versions[0].libraries
    assert library.name == 'dplyr'
    assert 'incomplete library metadata' in caplog.text


def test_should_return_libraries_sorted_by_ecosystem_and_name(tmp_path: Path) -> None:
    image = _write_image(tmp_path / 'rstudio' / '4.4.1.sif')
    ggplot = '/usr/local/lib/R/site-library/ggplot2/DESCRIPTION'
    dplyr = '/usr/local/lib/R/site-library/dplyr/DESCRIPTION'
    aiohttp = '/usr/local/lib/python3.13/site-packages/aiohttp-3.13.2.dist-info/METADATA'
    runtime = FakeContainerRuntime(
        {
            **_library_probes(image),
            **_library_finds(
                image,
                '/usr/local',
                r_listing=f'{ggplot}\n{dplyr}\n',
                python_listing=f'{aiohttp}\n',
            ),
            (str(image), ('cat', ggplot)): 'Package: ggplot2\nVersion: 3.5.1\n',
            (str(image), ('cat', dplyr)): _DPLYR_TEXT,
            (str(image), ('cat', aiohttp)): _AIOHTTP_TEXT,
        }
    )

    packages = _scan(tmp_path, runtime)

    assert [(library.ecosystem, library.name) for library in packages[0].versions[0].libraries] == [
        ('python', 'aiohttp'),
        ('r', 'dplyr'),
        ('r', 'ggplot2'),
    ]


def test_should_return_the_same_libraries_on_every_scan_when_find_lists_them_out_of_order(
    tmp_path: Path,
) -> None:
    image = _write_image(tmp_path / 'rstudio' / '4.4.1.sif')
    ggplot = '/usr/local/lib/R/site-library/ggplot2/DESCRIPTION'
    dplyr = '/usr/local/lib/R/site-library/dplyr/DESCRIPTION'
    responses = {
        **_library_probes(image),
        **_library_finds(image, '/usr/local', r_listing=f'{ggplot}\n{dplyr}\n'),
        (str(image), ('cat', ggplot)): 'Package: ggplot2\nVersion: 3.5.1\n',
        (str(image), ('cat', dplyr)): _DPLYR_TEXT,
    }

    first = _scan(tmp_path, FakeContainerRuntime(responses))
    second = _scan(tmp_path, FakeContainerRuntime(responses))

    assert first == second
    assert [library.name for library in first[0].versions[0].libraries] == ['dplyr', 'ggplot2']


def test_should_not_probe_for_libraries_when_the_image_has_an_empty_path(tmp_path: Path) -> None:
    """The guard for every pre-library test in this file: an empty PATH must
    issue exactly the two env probes and nothing else."""
    image = _write_image(tmp_path / 'blast' / '2.15.0.sif')
    runtime = _RecordingRuntime(_env_probes(image))

    _scan(tmp_path, runtime)

    assert [command for _, command in runtime.commands] == [
        ('sh', '-c', 'echo $PATH'),
        ('sh', '-c', 'echo $MANPATH'),
    ]


# --------------------------------------------------------------------------
# degraded payloads and what may reach the cache
# --------------------------------------------------------------------------


def test_should_mark_an_image_degraded_and_uncacheable_when_its_path_probe_fails(
    tmp_path: Path,
) -> None:
    """A probe-failure payload is uploaded but must never be cached.

    A `.sif`'s bytes never change, so a cached empty payload would satisfy
    the digest-skip on every later scan — one 60s exec timeout on a cold
    image would blank it in the catalogue forever, with nothing ever
    re-probing it.
    """
    image = _write_image(tmp_path / 'broken' / '1.0.sif')

    result = scan_container_root(tmp_path, FakeContainerRuntime({}))

    assert result.degraded_image_paths == frozenset({str(image)})
    (version,) = result.packages[0].versions
    assert version.env == {}
    assert result.cacheable_packages() == []


def test_should_keep_binaries_and_libraries_when_only_the_manpath_probe_fails(
    tmp_path: Path,
) -> None:
    """The two env probes fail independently: a flaky MANPATH exec costs the
    man pages, not the binaries and libraries the already-answered PATH
    provides. (Sharing one try block cost all three, and the cache then made
    the loss permanent.)"""
    image = _write_image(tmp_path / 'blast' / '2.15.0.sif')
    responses = {
        (str(image), ('sh', '-c', 'echo $PATH')): '/opt/blast/bin\n',
        (str(image), executables_find_command('/opt/blast/bin')): '/opt/blast/bin/blastn\n',
        **_library_finds(image, '/opt/blast'),
    }

    result = scan_container_root(tmp_path, FakeContainerRuntime(responses))

    (version,) = result.packages[0].versions
    assert [binary.name for binary in version.binaries] == ['blastn']
    assert version.manpages == []
    assert version.env == {'PATH': ['/opt/blast/bin']}
    assert result.degraded_image_paths == frozenset({str(image)})


def test_should_mark_an_image_degraded_when_a_library_find_fails(tmp_path: Path) -> None:
    image = _write_image(tmp_path / 'rstudio' / '4.4.1.sif')
    responses = _library_probes(image)
    responses[(str(image), python_metadata_find_command('/usr/local'))] = ''

    result = scan_container_root(tmp_path, FakeContainerRuntime(responses))

    assert result.degraded_image_paths == frozenset({str(image)})


def test_should_mark_an_image_degraded_when_a_library_metadata_read_fails(
    tmp_path: Path,
) -> None:
    image = _write_image(tmp_path / 'rstudio' / '4.4.1.sif')
    description = '/usr/local/lib/R/site-library/dplyr/DESCRIPTION'
    responses = {
        **_library_probes(image),
        **_library_finds(image, '/usr/local', r_listing=f'{description}\n'),
    }

    result = scan_container_root(tmp_path, FakeContainerRuntime(responses))

    assert result.degraded_image_paths == frozenset({str(image)})


def test_should_mark_an_image_degraded_when_a_binary_listing_fails(tmp_path: Path) -> None:
    image = _write_image(tmp_path / 'blast' / '2.15.0.sif')
    responses = {
        (str(image), ('sh', '-c', 'echo $PATH')): '/opt/blast/scripts\n',
        (str(image), ('sh', '-c', 'echo $MANPATH')): '',
    }

    result = scan_container_root(tmp_path, FakeContainerRuntime(responses))

    assert result.degraded_image_paths == frozenset({str(image)})


def test_should_mark_an_image_degraded_when_a_manpage_listing_or_read_fails(
    tmp_path: Path,
) -> None:
    image = _write_image(tmp_path / 'blast' / '2.15.0.sif')
    listing_fails = {
        (str(image), ('sh', '-c', 'echo $PATH')): '',
        (str(image), ('sh', '-c', 'echo $MANPATH')): '/usr/share/man\n',
    }
    read_fails = {
        **listing_fails,
        (str(image), manpages_find_command('/usr/share/man')): '/usr/share/man/man1/blastn.1\n',
    }

    for responses in (listing_fails, read_fails):
        result = scan_container_root(tmp_path, FakeContainerRuntime(responses))
        assert result.degraded_image_paths == frozenset({str(image)})


def test_should_report_a_clean_scan_with_no_degraded_images(tmp_path: Path) -> None:
    image = _write_image(tmp_path / 'blast' / '2.15.0.sif')

    result = scan_container_root(tmp_path, FakeContainerRuntime(_env_probes(image)))

    assert result.degraded_image_paths == frozenset()
    assert result.cacheable_packages() == result.packages


def test_should_drop_only_the_degraded_version_from_the_cacheable_packages(
    tmp_path: Path,
) -> None:
    """One flaky version must not cost its siblings their digest-skip."""
    broken = _write_image(tmp_path / 'blast' / '1.0.sif', b'broken')
    healthy = _write_image(tmp_path / 'blast' / '2.15.0.sif', b'healthy')

    result = scan_container_root(tmp_path, FakeContainerRuntime(_env_probes(healthy)))

    assert [version.version for version in result.packages[0].versions] == ['1.0', '2.15.0']
    assert result.degraded_image_paths == frozenset({str(broken)})
    (cacheable,) = result.cacheable_packages()
    assert [version.version for version in cacheable.versions] == ['2.15.0']


def test_should_reuse_the_cached_payload_when_an_image_cannot_be_hashed(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A transient read blip must not become a catalogue removal.

    Full-snapshot semantics turn a dropped version into a REMOVED event on
    the server — losing the package, its binaries and its rendered man pages
    — even though the last scan's complete payload is sitting in the cache.
    Reusing it keeps the catalogue stable; the next scan re-hashes.
    """
    image = _write_image(tmp_path / 'blast' / '2.15.0.sif')
    cached = VersionPayload(
        version='2.15.0',
        image_path=str(image),
        image_digest='sha256:previously-uploaded',
        env={'PATH': ['/opt/blast/bin']},
    )

    def _hash_fails(image_path: Path) -> str:
        raise OSError(f'stale NFS handle: {image_path}')

    monkeypatch.setattr('ilifu_collector.containers._compute_digest', _hash_fails)

    with caplog.at_level(logging.WARNING):
        result = scan_container_root(
            tmp_path, FakeContainerRuntime({}), previous_versions={str(image): cached}
        )

    assert result.packages[0].versions == [cached]
    assert result.degraded_image_paths == frozenset()
    assert 'reusing its last uploaded scan' in caplog.text


def test_should_reuse_the_cached_payload_when_an_image_cannot_be_sniffed(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The legacy sniff is the *first* read of every image, so a read blip
    reaches it before the hash — and dropping the image there would remove it
    from the catalogue with its last complete payload sitting in the cache.
    An unreadable file gets one answer, whichever read notices first."""
    image = _write_image(tmp_path / 'blast' / '2.15.0.sif')
    cached = VersionPayload(
        version='2.15.0',
        image_path=str(image),
        image_digest='sha256:previously-uploaded',
        env={'PATH': ['/opt/blast/bin']},
    )
    real_open = Path.open

    def _open_fails_for_the_image(self: Path, *args: object, **kwargs: object) -> object:
        if self == image:
            raise OSError(f'stale NFS handle: {self}')
        return real_open(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, 'open', _open_fails_for_the_image)

    with caplog.at_level(logging.WARNING):
        result = scan_container_root(
            tmp_path, FakeContainerRuntime({}), previous_versions={str(image): cached}
        )

    assert [package.name for package in result.packages] == ['blast']
    assert result.packages[0].versions == [cached]
    assert result.degraded_image_paths == frozenset()
    assert 'reusing its last uploaded scan' in caplog.text


def test_should_warn_about_a_failed_sniff_when_the_image_scans_anyway(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sniff-time read blip that heals before the hash costs nothing — the
    image scans normally — but it must leave a trace: it is the only signal
    an operator chasing intermittent storage gets, and the one case where a
    legacy file would be exec'd unsniffed."""
    image = _write_image(tmp_path / 'blast' / '2.15.0.sif')
    real_open = Path.open
    sniffed = []

    def _open_fails_once(self: Path, *args: object, **kwargs: object) -> object:
        if self == image and not sniffed:
            sniffed.append(self)
            raise OSError(f'stale NFS handle: {self}')
        return real_open(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, 'open', _open_fails_once)

    with caplog.at_level(logging.WARNING):
        packages = _scan(tmp_path, FakeContainerRuntime(_env_probes(image)))

    assert [package.name for package in packages] == ['blast']
    assert 'could not sniff container image' in caplog.text


def test_should_propagate_an_unavailable_runtime_instead_of_skipping_every_image(
    tmp_path: Path,
) -> None:
    """A runtime that cannot exec anything is a scan-level failure.

    Treating it like a per-image `OSError` skip would upload an empty
    snapshot and report success on a node that cannot scan at all.
    """
    _write_image(tmp_path / 'blast' / '2.15.0.sif')

    class _UnavailableRuntime:
        def exec_capture(self, image_path: Path, command: tuple[str, ...]) -> str:
            raise ApptainerNotAvailableError('cannot run apptainer: not on PATH')

    with pytest.raises(ApptainerNotAvailableError, match='cannot run apptainer'):
        scan_container_root(tmp_path, _UnavailableRuntime())


# --------------------------------------------------------------------------
# the in-image listing commands
# --------------------------------------------------------------------------


class TestListingFindCommands:
    """The binary and man page finds, pinned the way the library finds are.

    They are `FakeContainerRuntime` keys throughout this file, and their
    exit-status rule decides whether a perfectly healthy image is called
    degraded.
    """

    def test_should_exit_zero_when_a_path_directory_is_missing(self) -> None:
        """Real sh: a PATH entry that does not exist inside the image
        (`/usr/local/sbin` on an alpine base) is the normal case — find exits
        1 with its complaints discarded, and prints the hits it did find."""
        command = executables_find_command('/nonexistent-dir-for-this-test')

        completed = subprocess.run(list(command), capture_output=True)

        assert completed.returncode == 0
        assert completed.stdout == b''

    def test_should_exit_zero_when_a_manpath_directory_is_missing(self) -> None:
        command = manpages_find_command('/nonexistent-dir-for-this-test')

        completed = subprocess.run(list(command), capture_output=True)

        assert completed.returncode == 0
        assert completed.stdout == b''

    def test_should_exit_nonzero_when_find_itself_cannot_run(self) -> None:
        """A broken or absent in-image `find` (exit 127) must still fail the
        exec, so the image is warned about and marked degraded rather than
        catalogued as having no binaries at all."""
        command = executables_find_command('/nonexistent-dir-for-this-test')

        completed = subprocess.run(
            ['/bin/sh', '-c', command[2]],
            capture_output=True,
            env={'PATH': '/nonexistent-bin-for-this-test'},
        )

        assert completed.returncode != 0

    def test_should_quote_a_directory_containing_shell_metacharacters(self) -> None:
        """The directory comes from the image's own $PATH — image-controlled
        data reaching a shell. A backquote must arrive at find as part of a
        filename, never at sh as a command substitution."""
        command = manpages_find_command('/opt/we`rm -rf`ird/man')

        assert "'/opt/we`rm -rf`ird/man'" in command[2]


def test_should_not_mark_the_image_degraded_when_a_listed_directory_is_missing_inside_it(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A PATH or MANPATH entry with nothing behind it inside the image is
    ordinary, not a probe failure. Marking it degraded kept the image out of
    the scan cache — and a `.sif`'s bytes never change, so every later scan
    re-hashed and re-probed an image that had nothing wrong with it.
    """
    image = _write_image(tmp_path / 'blast' / '2.15.0.sif')
    responses = {
        (str(image), ('sh', '-c', 'echo $PATH')): '/usr/local/bin\n',
        (str(image), ('sh', '-c', 'echo $MANPATH')): '/usr/local/share/man\n',
        # What a real sh returns for a missing start point: exit 0, no hits.
        (str(image), executables_find_command('/usr/local/bin')): '',
        (str(image), manpages_find_command('/usr/local/share/man')): '',
        **_library_finds(image, '/usr/local'),
    }

    with caplog.at_level(logging.WARNING):
        result = scan_container_root(tmp_path, FakeContainerRuntime(responses))

    (version,) = result.packages[0].versions
    assert version.binaries == []
    assert version.manpages == []
    assert result.degraded_image_paths == frozenset()
    assert result.cacheable_packages() == result.packages
    assert caplog.text == ''


def test_should_still_mark_the_image_degraded_when_a_listing_exec_breaks(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Tolerating find's exit 1 must not tolerate a broken exec: no `find`
    inside the image, an apptainer FATAL or a timeout still costs that one
    listing and keeps the image out of the scan cache."""
    image = _write_image(tmp_path / 'blast' / '2.15.0.sif')
    responses = {
        (str(image), ('sh', '-c', 'echo $PATH')): '/usr/local/bin\n',
        (str(image), ('sh', '-c', 'echo $MANPATH')): '/usr/share/man\n',
        (str(image), executables_find_command('/usr/local/bin')): '/usr/local/bin/blastn\n',
        # deliberately no man page listing response, so that exec fails
        **_library_finds(image, '/usr/local'),
    }

    with caplog.at_level(logging.WARNING):
        result = scan_container_root(tmp_path, FakeContainerRuntime(responses))

    (version,) = result.packages[0].versions
    assert [binary.name for binary in version.binaries] == ['blastn']
    assert version.manpages == []
    assert result.degraded_image_paths == frozenset({str(image)})
    assert 'could not list man pages' in caplog.text
