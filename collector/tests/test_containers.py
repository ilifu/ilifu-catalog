"""Tests for scanning a container root.

Every apptainer interaction goes through `FakeContainerRuntime`, so none of
this requires apptainer to be installed. `.sif` files are real files under
`tmp_path` (their bytes are hashed for the digest), which is the only
filesystem behaviour containers.py itself performs — everything "inside" the
image is a canned response.
"""

import hashlib
import logging
from pathlib import Path

import pytest

from ilifu_collector.containers import ContainerRootNotFoundError, scan_container_root
from ilifu_collector.runtime import FakeContainerRuntime
from ilifu_contracts.snapshot import VersionPayload


def _sha256_digest(data: bytes) -> str:
    return f'sha256:{hashlib.sha256(data).hexdigest()}'


def test_should_raise_when_root_does_not_exist(tmp_path: Path) -> None:
    with pytest.raises(ContainerRootNotFoundError, match='does not exist'):
        scan_container_root(tmp_path / 'nonexistent', FakeContainerRuntime({}))


def test_should_return_empty_list_when_root_has_no_package_directories(tmp_path: Path) -> None:
    assert scan_container_root(tmp_path, FakeContainerRuntime({})) == []


def test_should_ignore_a_package_directory_with_no_sif_files(tmp_path: Path) -> None:
    (tmp_path / 'blast' / 'notes.txt').parent.mkdir(parents=True)
    (tmp_path / 'blast' / 'notes.txt').write_text('hello\n')

    assert scan_container_root(tmp_path, FakeContainerRuntime({})) == []


def test_should_scan_an_image_for_path_binaries_and_manpages(tmp_path: Path) -> None:
    image_path = tmp_path / 'blast' / '2.15.0.sif'
    image_path.parent.mkdir(parents=True)
    image_path.write_bytes(b'fake sif contents')

    runtime = FakeContainerRuntime(
        {
            (str(image_path), ('sh', '-c', 'echo $PATH')): '/usr/local/bin:/usr/bin\n',
            (str(image_path), ('sh', '-c', 'echo $MANPATH')): '/usr/local/share/man\n',
            (
                str(image_path),
                ('find', '/usr/local/bin', '-maxdepth', '1', '-type', 'f', '-executable'),
            ): ('/usr/local/bin/blastn\n/usr/local/bin/blastp\n'),
            (
                str(image_path),
                ('find', '/usr/bin', '-maxdepth', '1', '-type', 'f', '-executable'),
            ): '',
            (
                str(image_path),
                ('find', '/usr/local/share/man', '-type', 'f'),
            ): '/usr/local/share/man/man1/blastn.1\n/usr/local/share/man/man1/blastp.1.gz\n',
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

    packages = scan_container_root(tmp_path, runtime)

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

    packages = scan_container_root(
        tmp_path, runtime, previous_versions={str(image_path): previous_version}
    )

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

    packages = scan_container_root(
        tmp_path, runtime, previous_versions={str(image_path): previous_version}
    )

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

    packages = scan_container_root(tmp_path, runtime)

    assert [version.version for version in packages[0].versions] == ['2.13.0', '2.15.0']


def test_should_return_packages_sorted_by_name(tmp_path: Path) -> None:
    responses: dict[tuple[str, tuple[str, ...]], str] = {}
    for package_name in ('samtools', 'blast'):
        image_path = tmp_path / package_name / '1.0.sif'
        image_path.parent.mkdir(parents=True)
        image_path.write_bytes(package_name.encode())
        responses[(str(image_path), ('sh', '-c', 'echo $PATH'))] = ''
        responses[(str(image_path), ('sh', '-c', 'echo $MANPATH'))] = ''

    packages = scan_container_root(tmp_path, FakeContainerRuntime(responses))

    assert [package.name for package in packages] == ['blast', 'samtools']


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
        packages = scan_container_root(tmp_path, runtime)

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
        packages = scan_container_root(tmp_path, runtime)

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
            (str(image_path), ('find', '/usr/share/man', '-type', 'f')): (
                '/usr/share/man/man1/README\n/usr/share/man/notaman/foo.1\n'
            ),
        }
    )

    with caplog.at_level(logging.WARNING):
        packages = scan_container_root(tmp_path, runtime)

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
            (
                str(image_path),
                ('find', '/usr/share/man', '-type', 'f'),
            ): '/usr/share/man/man1/blastn.1\n',
            # deliberately no `cat` response configured, so reading fails
        }
    )

    with caplog.at_level(logging.WARNING):
        packages = scan_container_root(tmp_path, runtime)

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

    packages = scan_container_root(tmp_path, runtime)

    assert packages[0].versions[0].env == {}
