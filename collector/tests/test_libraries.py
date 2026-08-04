"""Tests for reading installed R libraries and Python distributions.

Real trees under `tmp_path` throughout — real `DESCRIPTION` files, real
`.dist-info` directories — because directory layout and metadata parsing are
exactly what is under test. The fixtures mirror what is actually on the ilifu
cluster; where a case looks contrived it is usually not (see the two
`site-packages` trees under one prefix, which `mamba` really ships).
"""

import logging
import os
import stat
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

from ilifu_collector.libraries import (
    ECOSYSTEM_PYTHON,
    ECOSYSTEM_R,
    find_existing_start_points_command,
    library_from_metadata_text,
    python_metadata_find_command,
    r_library_rank,
    r_metadata_find_command,
    scan_libraries,
)
from ilifu_collector.lmod import ModuleRecord


@pytest.mark.parametrize(
    ('path_entry', 'expected_prefix'),
    [
        ('/software/R/4.4.1/bin', '/software/R/4.4.1'),
        ('/software/R/4.4.1/sbin', '/software/R/4.4.1'),
        ('/opt/wrappers', '/opt/wrappers'),
        ('/bin', '/'),
    ],
)
def test_should_derive_the_same_prefix_in_both_scanners_when_given_one_path_entry(
    path_entry: str, expected_prefix: str
) -> None:
    """A copy that drifts makes module and container roots derive different
    prefixes from the same PATH — one side silently reporting no libraries,
    the exact failure the shared `PREFIX_BIN_DIR_NAMES` exists to prevent.

    Run through both derivations rather than asserting the two modules import
    the same object: that held while `_derive_prefix` and `_install_prefixes`
    were both broken, and what has to agree is the prefix each produces."""
    from ilifu_collector import containers, modules

    module_record = ModuleRecord(
        name='R', version='4.4.1', full_name='R/4.4.1', modulefile='/modules/R/4.4.1.lua'
    )

    assert modules._derive_prefix([path_entry], module_record) == expected_prefix
    assert containers._install_prefixes([path_entry]) == [expected_prefix]


@pytest.mark.parametrize(
    ('file_path', 'expected_rank'),
    [
        ('/usr/lib/R/site-library/dplyr/DESCRIPTION', 0),
        ('/usr/lib/R/library/stats/DESCRIPTION', 1),
        ('/opt/elsewhere/dplyr/DESCRIPTION', 2),
    ],
)
def test_should_rank_an_r_metadata_path_by_its_library_trees_precedence(
    file_path: str, expected_rank: int
) -> None:
    """`site-library` outranks `library` because that is `.libPaths()` order,
    and the rank comes from the tuple's index so adding a tree to
    `_R_LIBRARY_DIR_NAMES` ranks it without a second edit elsewhere."""
    assert r_library_rank(file_path) == expected_rank


# `/software/common/R/4.4.1/lib/R/library/dplyr/DESCRIPTION`, abridged. Note
# the continuation lines and the `Description:` field, which a naive
# line-splitter mistakes for structure.
DPLYR_DESCRIPTION = """Type: Package
Package: dplyr
Title: A Grammar of Data Manipulation
Version: 1.1.4
Authors@R: c(
    person("Hadley", "Wickham", , "hadley@posit.co", role = c("aut", "cre")),
    person("Posit Software, PBC", role = c("cph", "fnd"))
  )
Description: A fast, consistent tool for working with data frame like
    objects, both in memory and out of memory.
License: MIT + file LICENSE
"""

# `aiohttp-3.13.2.dist-info/METADATA`, abridged.
AIOHTTP_METADATA = """Metadata-Version: 2.4
Name: aiohttp
Version: 3.13.2
Summary: Async http client/server framework (asyncio)
Project-URL: Homepage, https://github.com/aio-libs/aiohttp
Project-URL: Chat: Matrix, https://matrix.to/#/#aio-libs:matrix.org
Classifier: Development Status :: 5 - Production/Stable
Classifier: Intended Audience :: Developers

# aiohttp

Read the docs. To pin an older release:

    Version: 1.0.0

That line is prose, not metadata.
"""


def _raising(error: OSError) -> Callable[..., object]:
    """A stand-in method that always raises `error`, whatever it is given."""

    def _always_raises(*args: object, **kwargs: object) -> object:
        raise error

    return _always_raises


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def _r_library(prefix: Path, name: str, description: str) -> None:
    _write(prefix / 'lib' / 'R' / 'library' / name / 'DESCRIPTION', description)


def _python_dist(prefix: Path, interpreter: str, dist: str, metadata: str) -> None:
    _write(
        prefix / 'lib' / interpreter / 'site-packages' / f'{dist}.dist-info' / 'METADATA',
        metadata,
    )


class TestRLibraries:
    def test_should_read_a_library_when_the_prefix_has_an_r_library_tree(
        self, tmp_path: Path
    ) -> None:
        _r_library(tmp_path, 'dplyr', DPLYR_DESCRIPTION)

        libraries = scan_libraries(tmp_path)

        assert [(lib.ecosystem, lib.name, lib.version) for lib in libraries] == [
            (ECOSYSTEM_R, 'dplyr', '1.1.4')
        ]

    def test_should_take_the_package_field_rather_than_the_directory_name(
        self, tmp_path: Path
    ) -> None:
        # The two normally agree, and when they do not the metadata is right —
        # a directory can be renamed, `Package:` is what R itself reports.
        _write(
            tmp_path / 'lib' / 'R' / 'library' / 'renamed' / 'DESCRIPTION',
            'Package: dplyr\nVersion: 1.1.4\n',
        )

        assert scan_libraries(tmp_path)[0].name == 'dplyr'

    def test_should_not_be_confused_by_a_continuation_line(self, tmp_path: Path) -> None:
        # `Authors@R:` and `Description:` both continue over indented lines,
        # and one of dplyr's contains `person(...)` with a colon in it.
        _r_library(tmp_path, 'dplyr', DPLYR_DESCRIPTION)

        assert scan_libraries(tmp_path)[0].version == '1.1.4'

    def test_should_skip_a_library_whose_metadata_names_no_version(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        _r_library(tmp_path, 'broken', 'Package: broken\nTitle: No version here\n')
        _r_library(tmp_path, 'dplyr', DPLYR_DESCRIPTION)

        libraries = scan_libraries(tmp_path)

        assert [lib.name for lib in libraries] == ['dplyr']
        assert 'incomplete library metadata' in caplog.text

    def test_should_ignore_a_directory_with_no_description_file(self, tmp_path: Path) -> None:
        (tmp_path / 'lib' / 'R' / 'library' / 'Meta').mkdir(parents=True)
        _r_library(tmp_path, 'dplyr', DPLYR_DESCRIPTION)

        assert [lib.name for lib in scan_libraries(tmp_path)] == ['dplyr']


class TestPythonDistributions:
    def test_should_read_a_distribution_from_its_dist_info_metadata(self, tmp_path: Path) -> None:
        _python_dist(tmp_path, 'python3.13', 'aiohttp-3.13.2', AIOHTTP_METADATA)

        libraries = scan_libraries(tmp_path)

        assert [(lib.ecosystem, lib.name, lib.version) for lib in libraries] == [
            (ECOSYSTEM_PYTHON, 'aiohttp', '3.13.2')
        ]

    def test_should_stop_reading_at_the_blank_line_before_the_body(self, tmp_path: Path) -> None:
        """A README containing `Version: 1.0.0` must not become the version.

        METADATA is headers, a blank line, then the project's entire README —
        which for a Python package very often contains lines that look exactly
        like metadata. AIOHTTP_METADATA's body has one on purpose.
        """
        _python_dist(tmp_path, 'python3.13', 'aiohttp-3.13.2', AIOHTTP_METADATA)

        assert scan_libraries(tmp_path)[0].version == '3.13.2'

    def test_should_keep_the_first_value_when_a_field_legitimately_repeats(
        self, tmp_path: Path
    ) -> None:
        # `Project-URL` and `Classifier` repeat by design, so "last wins"
        # would be the wrong rule to generalise from.
        _python_dist(tmp_path, 'python3.13', 'aiohttp-3.13.2', AIOHTTP_METADATA)

        assert scan_libraries(tmp_path)[0].name == 'aiohttp'

    def test_should_read_an_egg_info_directory(self, tmp_path: Path) -> None:
        # Real: `/software/common/python/2.7.18` still ships these.
        _write(
            tmp_path / 'lib' / 'python2.7' / 'site-packages' / 'six-1.16.0.egg-info' / 'PKG-INFO',
            'Metadata-Version: 1.2\nName: six\nVersion: 1.16.0\n',
        )

        assert [(lib.name, lib.version) for lib in scan_libraries(tmp_path)] == [('six', '1.16.0')]

    def test_should_read_a_flat_egg_info_file(self, tmp_path: Path) -> None:
        _write(
            tmp_path / 'lib' / 'python2.7' / 'site-packages' / 'six.egg-info',
            'Metadata-Version: 1.2\nName: six\nVersion: 1.16.0\n',
        )

        assert [(lib.name, lib.version) for lib in scan_libraries(tmp_path)] == [('six', '1.16.0')]

    def test_should_ignore_the_importable_package_directories(self, tmp_path: Path) -> None:
        # site-packages holds both the metadata directories and the importable
        # modules themselves; only the former describe an installation.
        _python_dist(tmp_path, 'python3.13', 'aiohttp-3.13.2', AIOHTTP_METADATA)
        (tmp_path / 'lib' / 'python3.13' / 'site-packages' / 'aiohttp').mkdir()
        (tmp_path / 'lib' / 'python3.13' / 'site-packages' / 'aiohttp' / '__init__.py').touch()

        assert len(scan_libraries(tmp_path)) == 1

    def test_should_read_every_interpreter_tree_under_one_prefix(self, tmp_path: Path) -> None:
        _python_dist(tmp_path, 'python3.12', 'numpy-1.26.4', 'Name: numpy\nVersion: 1.26.4\n')
        _python_dist(tmp_path, 'python3.13', 'aiohttp-3.13.2', AIOHTTP_METADATA)

        assert [lib.name for lib in scan_libraries(tmp_path)] == ['aiohttp', 'numpy']


class TestDeduplicationAndOrder:
    def test_should_report_one_entry_when_two_interpreter_trees_share_a_distribution(
        self, tmp_path: Path
    ) -> None:
        """Real, not hypothetical: `mamba` ships both `lib/python3.12` and
        `lib/python3.1`, holding the same distributions.

        Without this the payload would carry a duplicate `(ecosystem, name)`,
        which the contract rejects outright — so a whole root's scan would 422
        on one oddly-laid-out install.
        """
        _python_dist(tmp_path, 'python3.1', 'numpy-1.26.4', 'Name: numpy\nVersion: 1.26.4\n')
        _python_dist(tmp_path, 'python3.12', 'numpy-1.26.4', 'Name: numpy\nVersion: 1.26.4\n')

        assert [lib.name for lib in scan_libraries(tmp_path)] == ['numpy']

    def test_should_resolve_a_conflict_the_same_way_on_every_scan(self, tmp_path: Path) -> None:
        """First wins over a *sorted* walk, so the answer cannot flap.

        `os.scandir` order is not a promise on shared cluster storage. If the
        winner varied, the server's diff would see a changed version and write
        an "updated ... libraries" change event on every scan of an install
        nobody had touched.
        """
        _python_dist(tmp_path, 'python3.1', 'numpy-1.26.4', 'Name: numpy\nVersion: 1.26.4\n')
        _python_dist(tmp_path, 'python3.12', 'numpy-2.1.0', 'Name: numpy\nVersion: 2.1.0\n')

        first = scan_libraries(tmp_path)
        second = scan_libraries(tmp_path)

        assert first == second
        assert first[0].version == '1.26.4'

    def test_should_sort_by_ecosystem_then_name(self, tmp_path: Path) -> None:
        _r_library(tmp_path, 'dplyr', DPLYR_DESCRIPTION)
        _r_library(tmp_path, 'ggplot2', 'Package: ggplot2\nVersion: 3.5.1\n')
        _python_dist(tmp_path, 'python3.13', 'aiohttp-3.13.2', AIOHTTP_METADATA)
        _python_dist(tmp_path, 'python3.13', 'numpy-2.1.0', 'Name: numpy\nVersion: 2.1.0\n')

        libraries = scan_libraries(tmp_path)

        assert [(lib.ecosystem, lib.name) for lib in libraries] == [
            (ECOSYSTEM_PYTHON, 'aiohttp'),
            (ECOSYSTEM_PYTHON, 'numpy'),
            (ECOSYSTEM_R, 'dplyr'),
            (ECOSYSTEM_R, 'ggplot2'),
        ]

    def test_should_keep_one_name_in_both_ecosystems(self, tmp_path: Path) -> None:
        # `jsonlite` exists on CRAN and on PyPI, and they are different things.
        _r_library(tmp_path, 'jsonlite', 'Package: jsonlite\nVersion: 1.8.9\n')
        _python_dist(tmp_path, 'python3.13', 'jsonlite-0.1.0', 'Name: jsonlite\nVersion: 0.1.0\n')

        assert len(scan_libraries(tmp_path)) == 2


class TestAbsentAndUnreadableTrees:
    def test_should_report_nothing_when_the_prefix_has_neither_tree(self, tmp_path: Path) -> None:
        (tmp_path / 'bin').mkdir()

        assert scan_libraries(tmp_path) == []

    def test_should_report_nothing_when_the_prefix_does_not_exist(self, tmp_path: Path) -> None:
        # A container-wrapper module derives a prefix that is a directory of
        # shell scripts, or nothing at all. Neither is an error.
        assert scan_libraries(tmp_path / 'nowhere') == []

    # NOTE: the three below force the OSError rather than producing one with
    # `chmod(0o000)`, so they exercise the same branches whatever user the
    # suite runs as. The documented local test recipe runs in a container as
    # root, where a permission-based fixture silently proves nothing — and
    # these are precisely the branches whose absence takes down a whole scan.
    # The chmod test that follows keeps the realism, and may skip.

    def test_should_warn_and_continue_when_a_directory_cannot_be_listed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """One EACCES must not take down the scan.

        Shared cluster storage has directories the collector cannot read, and
        losing a root's whole catalogue to one of them is far worse than
        losing one library.
        """
        _r_library(tmp_path, 'dplyr', DPLYR_DESCRIPTION)
        monkeypatch.setattr(Path, 'glob', _raising(PermissionError('Permission denied')))

        assert scan_libraries(tmp_path) == []
        assert 'could not list' in caplog.text

    def test_should_warn_and_continue_when_a_file_cannot_be_stat_ed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        # `Path.is_file()` lets EACCES through rather than answering False, so
        # the ordinary "is there a DESCRIPTION here" test raises from inside an
        # unreadable directory.
        _r_library(tmp_path, 'dplyr', DPLYR_DESCRIPTION)
        monkeypatch.setattr(Path, 'is_file', _raising(PermissionError('Permission denied')))

        assert scan_libraries(tmp_path) == []
        assert 'could not read' in caplog.text

    def test_should_warn_and_continue_when_metadata_cannot_be_opened(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        _r_library(tmp_path, 'dplyr', DPLYR_DESCRIPTION)
        monkeypatch.setattr(Path, 'open', _raising(PermissionError('Permission denied')))

        assert scan_libraries(tmp_path) == []
        assert 'could not read library metadata' in caplog.text

    @pytest.mark.skipif(os.geteuid() == 0, reason='root ignores file permissions')
    def test_should_skip_only_the_unreadable_library_when_a_real_file_is_locked(
        self, tmp_path: Path
    ) -> None:
        """The same thing again, with real permissions rather than a stub.

        Worth keeping despite the overlap: it is the only check that the
        errors above are the ones a real EACCES actually raises, at the call
        sites where it actually raises them.
        """
        _r_library(tmp_path, 'dplyr', DPLYR_DESCRIPTION)
        _r_library(tmp_path, 'locked', 'Package: locked\nVersion: 1.0\n')
        locked = tmp_path / 'lib' / 'R' / 'library' / 'locked' / 'DESCRIPTION'
        locked.chmod(0o000)
        try:
            libraries = scan_libraries(tmp_path)
        finally:
            locked.chmod(stat.S_IRUSR | stat.S_IWUSR)

        assert [lib.name for lib in libraries] == ['dplyr']


class TestDecodingUnderAnAsciiLocale:
    """Metadata is decoded as UTF-8, not through the machine's locale.

    `errors='replace'` alone hides this rather than fixing it: text mode
    defaults to `locale.getencoding()`, so under `LANG=C` a non-ASCII byte is
    *successfully* replaced with U+FFFD and the library is stored under a
    mangled name. Nothing ever corrects it, because the mangling is stable —
    every rescan reads the same bytes through the same wrong codec, so the
    diff sees no change and writes no event.

    See `conftest.c_locale_python` for why this cannot be tested in-process.
    """

    def test_should_read_metadata_as_utf8_when_the_locale_is_ascii(
        self, tmp_path: Path, c_locale_python: Callable[[str], str]
    ) -> None:
        # A real case: several CRAN packages carry an accented author name,
        # and `Encoding: UTF-8` is a declared DESCRIPTION field.
        _r_library(tmp_path, 'café', 'Package: café\nVersion: 1.0.0\nEncoding: UTF-8\n')

        output = c_locale_python(
            'from pathlib import Path\n'
            'from ilifu_collector.libraries import scan_libraries\n'
            f'for library in scan_libraries(Path({str(tmp_path)!r})):\n'
            '    print(library.name, library.version)\n'
        )

        assert output.strip() == 'café 1.0.0'


class TestInstallLayoutsBeyondLibSlashLibrary:
    """`lib/R/library` and `lib/python*/site-packages` are not the only trees.

    Both omissions cost libraries silently — the scan succeeds and simply
    reports fewer — which is the failure mode this package exists to avoid.

    - **`lib64`** is where the RHEL family, the usual HPC base, installs both
      Python and R on a 64-bit host.
    - **`site-library`** is R's `.Library.site`, and on a managed R install it
      is where every CRAN package lands. `library` alone is R's *bundled* set
      of about 30 — so a prefix using `site-library` reports those and none of
      the hundreds someone actually searches for.
    """

    def test_should_read_an_r_library_from_site_library(self, tmp_path: Path) -> None:
        _write(tmp_path / 'lib' / 'R' / 'site-library' / 'dplyr' / 'DESCRIPTION', DPLYR_DESCRIPTION)

        libraries = scan_libraries(tmp_path)

        assert [(lib.ecosystem, lib.name) for lib in libraries] == [(ECOSYSTEM_R, 'dplyr')]

    def test_should_read_an_r_library_from_lib64(self, tmp_path: Path) -> None:
        _write(tmp_path / 'lib64' / 'R' / 'library' / 'dplyr' / 'DESCRIPTION', DPLYR_DESCRIPTION)

        libraries = scan_libraries(tmp_path)

        assert [(lib.ecosystem, lib.name) for lib in libraries] == [(ECOSYSTEM_R, 'dplyr')]

    def test_should_read_a_python_distribution_from_lib64(self, tmp_path: Path) -> None:
        _write(
            tmp_path
            / 'lib64'
            / 'python3.13'
            / 'site-packages'
            / 'aiohttp-3.13.2.dist-info'
            / 'METADATA',
            AIOHTTP_METADATA,
        )

        libraries = scan_libraries(tmp_path)

        assert [(lib.ecosystem, lib.name) for lib in libraries] == [(ECOSYSTEM_PYTHON, 'aiohttp')]

    def test_should_prefer_site_library_over_the_bundled_library_for_the_same_name(
        self, tmp_path: Path
    ) -> None:
        """R's own search order, not an arbitrary tie-break.

        `.Library.site` precedes `.Library` on `.libPaths()`, so when both
        trees carry a package it is site-library's copy that `library(dplyr)`
        actually loads. Reporting the bundled version instead would state a
        version number nobody on the cluster is running.
        """
        _write(
            tmp_path / 'lib' / 'R' / 'library' / 'dplyr' / 'DESCRIPTION',
            'Package: dplyr\nVersion: 1.0.0\n',
        )
        _write(
            tmp_path / 'lib' / 'R' / 'site-library' / 'dplyr' / 'DESCRIPTION',
            'Package: dplyr\nVersion: 1.1.4\n',
        )

        libraries = scan_libraries(tmp_path)

        assert [(lib.name, lib.version) for lib in libraries] == [('dplyr', '1.1.4')]


class TestMetadataText:
    """`library_from_metadata_text` — the parser the container scanner feeds
    with `cat` output. Same three line rules as the file path; asserted here
    directly because the container side has no file for the file-based tests
    to reach them through."""

    def test_should_read_an_r_library_when_given_description_text(self) -> None:
        library = library_from_metadata_text(
            DPLYR_DESCRIPTION, ECOSYSTEM_R, source='/usr/local/lib/R/site-library/dplyr'
        )

        assert library is not None
        assert (library.ecosystem, library.name, library.version) == ('r', 'dplyr', '1.1.4')

    def test_should_read_a_distribution_when_given_python_metadata_text(self) -> None:
        library = library_from_metadata_text(
            AIOHTTP_METADATA, ECOSYSTEM_PYTHON, source='aiohttp-3.13.2.dist-info/METADATA'
        )

        assert library is not None
        assert (library.ecosystem, library.name, library.version) == (
            'python',
            'aiohttp',
            '3.13.2',
        )

    def test_should_stop_at_the_blank_line_when_parsing_metadata_text(self) -> None:
        """AIOHTTP_METADATA's body deliberately carries a prose `Version:
        1.0.0` install snippet after the blank line."""
        library = library_from_metadata_text(AIOHTTP_METADATA, ECOSYSTEM_PYTHON, source='x')

        assert library is not None
        assert library.version == '3.13.2'

    def test_should_skip_continuation_lines_when_parsing_metadata_text(self) -> None:
        """dplyr's `Authors@R:` continuation contains `person(...)`, which a
        line-splitter reads as a field."""
        library = library_from_metadata_text(DPLYR_DESCRIPTION, ECOSYSTEM_R, source='x')

        assert library is not None
        assert library.name == 'dplyr'

    def test_should_keep_the_first_value_when_a_field_repeats_in_metadata_text(self) -> None:
        text = 'Name: first\nVersion: 1.0\nName: second\n'

        library = library_from_metadata_text(text, ECOSYSTEM_PYTHON, source='x')

        assert library is not None
        assert library.name == 'first'

    def test_should_return_nothing_and_name_the_source_when_metadata_text_has_no_version(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.WARNING):
            library = library_from_metadata_text(
                'Package: broken\n', ECOSYSTEM_R, source='/images/r.sif!/broken/DESCRIPTION'
            )

        assert library is None
        assert 'incomplete library metadata' in caplog.text
        assert '/images/r.sif!/broken/DESCRIPTION' in caplog.text

    def test_should_skip_a_library_whose_metadata_overflows_the_contract(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The contract bounds name/version because they come from files
        nobody in this project wrote. An over-long value raised
        `ValidationError` — caught nowhere on either scan path — so one
        absurd metadata file inside one image aborted the whole root's scan,
        forever, under `watch`."""
        text = 'Name: ' + 'x' * 250 + '\nVersion: 1.0\n'

        with caplog.at_level(logging.WARNING):
            library = library_from_metadata_text(
                text, ECOSYSTEM_PYTHON, source='/images/py.sif!/weird/METADATA'
            )

        assert library is None
        assert 'invalid library metadata' in caplog.text
        assert '/images/py.sif!/weird/METADATA' in caplog.text


class TestMidReadFailure:
    def test_should_keep_the_headers_parsed_before_a_mid_read_failure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Name and Version usually arrive in the first buffered read; an
        EIO on a later one (megabytes of Requires-Dist off shared storage)
        must not discard them — dropping the library entirely is a REMOVED
        change event under full-snapshot semantics."""
        _r_library(tmp_path, 'dplyr', DPLYR_DESCRIPTION)

        class _FailsAfterTheHeaders:
            def __init__(self) -> None:
                self._lines = iter(['Package: dplyr\n', 'Version: 1.1.4\n', None])

            def __enter__(self) -> '_FailsAfterTheHeaders':
                return self

            def __exit__(self, *exc_info: object) -> None:
                return None

            def __iter__(self) -> '_FailsAfterTheHeaders':
                return self

            def __next__(self) -> str:
                line = next(self._lines)
                if line is None:
                    raise OSError('stale NFS file handle')
                return line

        monkeypatch.setattr(Path, 'open', lambda self, *args, **kwargs: _FailsAfterTheHeaders())

        with caplog.at_level(logging.WARNING):
            libraries = scan_libraries(tmp_path)

        assert [(lib.name, lib.version) for lib in libraries] == [('dplyr', '1.1.4')]
        assert 'could not read library metadata' in caplog.text


class TestFindCommandBuilders:
    """The two in-image find commands, pinned literally: they become
    `FakeContainerRuntime` keys in test_containers.py, and their shape is
    layout knowledge that must live beside the layout constants."""

    def test_should_build_the_r_find_command_when_given_a_prefix(self) -> None:
        assert r_metadata_find_command('/usr/local') == (
            'sh',
            '-c',
            'set --; for candidate in /usr/local/lib/R/site-library /usr/local/lib/R/library '
            '/usr/local/lib64/R/site-library /usr/local/lib64/R/library; '
            'do [ -d "$candidate" ] && set -- "$@" "$candidate"; done; '
            '[ "$#" -eq 0 ] || find "$@" -maxdepth 2 -name DESCRIPTION -type f',
        )

    def test_should_build_the_python_find_command_when_given_a_prefix(self) -> None:
        assert python_metadata_find_command('/usr/local') == (
            'sh',
            '-c',
            'set --; for candidate in /usr/local/lib /usr/local/lib64; '
            'do [ -d "$candidate" ] && set -- "$@" "$candidate"; done; '
            '[ "$#" -eq 0 ] || find "$@" -maxdepth 4 -type f \'(\' '
            "-path '*/site-packages/*.dist-info/METADATA' -o "
            "-path '*/site-packages/*.egg-info/PKG-INFO' -o "
            "-path '*/site-packages/*.egg-info' -o "
            "-path '*/dist-packages/*.dist-info/METADATA' -o "
            "-path '*/dist-packages/*.egg-info/PKG-INFO' -o "
            "-path '*/dist-packages/*.egg-info' ')'",
        )

    def test_should_not_discard_finds_diagnostics_or_rewrite_its_exit_status(self) -> None:
        """Both halves of the old tolerance wrapper are gone, and a reader
        adding one back should fail here first: GNU find exits 1 for *every*
        error, so `|| [ $? -eq 1 ]` forgave an unreadable directory as
        readily as a missing one, and `2>/dev/null` threw away the sentence
        that said which."""
        for command in (r_metadata_find_command('/usr/local'), python_metadata_find_command('/x')):
            assert '2>/dev/null' not in command[2]
            assert '$?' not in command[2]

    def test_should_render_a_root_prefix_without_doubling_the_slash(self) -> None:
        """`/bin` on an image's PATH derives the prefix `/`, and naive
        f-string joining rendered `//lib` — implementation-defined in POSIX,
        and a different command shape than every test pins."""
        command = r_metadata_find_command('/')

        assert '//' not in command[2]
        assert 'in /lib/R/site-library' in command[2]

    def test_should_exit_zero_when_the_start_dirs_are_merely_missing(self) -> None:
        """Real sh: a prefix with no library trees is the normal case — no
        start point survives the existence test, so find is never run and
        there is no failure to forgive."""
        command = r_metadata_find_command('/nonexistent-prefix-for-this-test')

        completed = subprocess.run(list(command), capture_output=True)

        assert completed.returncode == 0
        assert completed.stdout == b''
        assert completed.stderr == b''

    def test_should_list_the_start_dirs_that_exist_when_the_others_are_missing(
        self, tmp_path: Path
    ) -> None:
        """Real sh: a managed R install has `lib/R/site-library` and none of
        the other three trees. Dropping the missing start points must not
        drop the surviving one's hits with them."""
        library_dir = tmp_path / 'lib' / 'R' / 'site-library' / 'dplyr'
        library_dir.mkdir(parents=True)
        (library_dir / 'DESCRIPTION').write_text('Package: dplyr\nVersion: 1.1.4\n')

        completed = subprocess.run(
            list(r_metadata_find_command(str(tmp_path))), capture_output=True
        )

        assert completed.returncode == 0
        assert completed.stdout.decode().split() == [str(library_dir / 'DESCRIPTION')]

    @pytest.mark.skipif(os.geteuid() == 0, reason='root ignores file permissions')
    def test_should_exit_nonzero_when_a_start_dir_exists_but_cannot_be_read(
        self, tmp_path: Path
    ) -> None:
        """Real sh, and the failure the old tolerance wrapper swallowed: GNU
        find exits 1 for *every* error, not only "some start points had
        problems". `apptainer exec` runs as the invoking uid, so a root-owned
        mode-0700 directory inside an image is exactly this — and forgiving
        it recorded the image as cleanly scanned with an empty inventory,
        which the digest-skip then replayed forever."""
        locked = tmp_path / 'lib' / 'R' / 'site-library'
        locked.mkdir(parents=True)
        locked.chmod(0)
        try:
            completed = subprocess.run(
                list(r_metadata_find_command(str(tmp_path))), capture_output=True
            )
        finally:
            locked.chmod(stat.S_IRWXU)

        assert completed.returncode != 0
        assert b'site-library' in completed.stderr

    def test_should_exit_nonzero_when_find_itself_cannot_run(self, tmp_path: Path) -> None:
        """Real sh: a broken or absent in-image `find` (exit 127) must fail
        the exec so the scanner logs it and marks the image degraded —
        `|| true` made it indistinguishable from 'no libraries installed',
        silently, for images whose whole value is their library inventory.

        The prefix has to carry a real library tree: with no surviving start
        point the script has nothing to run find *for*, and reporting "no
        libraries" is then the honest answer whatever state find is in."""
        (tmp_path / 'lib' / 'R' / 'site-library').mkdir(parents=True)
        command = r_metadata_find_command(str(tmp_path))

        completed = subprocess.run(
            ['/bin/sh', '-c', command[2]],
            capture_output=True,
            env={'PATH': '/nonexistent-bin-for-this-test'},
        )

        assert completed.returncode != 0

    def test_should_quote_a_prefix_containing_shell_metacharacters_when_building_a_command(
        self,
    ) -> None:
        """The prefix comes from the image's own $PATH — image-controlled
        data, and this is the collector's first shell interpolation of any.
        A backquote must reach find as a filename, never the shell as a
        command substitution."""
        command = r_metadata_find_command('/opt/we`rm -rf`ird')

        assert '`' not in command[2].replace("'/opt/we`rm -rf`ird", '')
        assert "'/opt/we`rm -rf`ird/lib/R/site-library'" in command[2]

    @pytest.mark.parametrize(
        'build_command', [r_metadata_find_command, python_metadata_find_command]
    )
    @pytest.mark.parametrize('prefix', ['-delete', 'opt/tools', '.', ''])
    def test_should_raise_when_the_prefix_is_not_absolute(
        self, build_command: Callable[[str], tuple[str, str, str]], prefix: str
    ) -> None:
        """Quoting defends sh, not find's own argument parsing: `shlex.quote`
        leaves `-delete` bare, and find with a leading predicate defaults its
        start point to `.` — the collector's own cwd, which apptainer
        bind-mounts writable. A relative start point is meaningless anyway."""
        with pytest.raises(ValueError, match='absolute'):
            build_command(prefix)


class TestFindExistingStartPointsCommand:
    """The shared script all four in-image finds are built from."""

    def test_should_raise_when_any_start_point_is_not_absolute(self) -> None:
        """Every start point goes through the guard, not just the first: the
        library builders render four of them from one prefix, and a check
        that stopped at the head of the list would let the rest through."""
        with pytest.raises(ValueError, match='absolute'):
            find_existing_start_points_command(['/usr/local/bin', 'opt/bin'], '-type f')

    def test_should_exit_zero_without_running_find_when_given_no_start_points(self) -> None:
        """Real sh, for the empty word list POSIX permits but few scripts
        write: with nothing to look in, the script must succeed silently
        rather than fall through to a bare `find` reading its start point
        from the collector's own working directory."""
        command = find_existing_start_points_command([], '-name PWNED')

        completed = subprocess.run(list(command), capture_output=True)

        assert completed.returncode == 0
        assert completed.stdout == b''
        assert completed.stderr == b''
