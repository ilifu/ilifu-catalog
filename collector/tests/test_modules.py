"""Tests for scanning an lmod module root.

Fixtures build real directory trees under `tmp_path` — real `.lua`
modulefiles, real executable files, a real gzipped man page — because
filesystem behaviour (and lua-text parsing) is exactly what's under test.
"""

import gzip
import logging
import stat
from pathlib import Path

import pytest

from ilifu_collector.modules import ModuleRootNotFoundError, scan_module_root


def _make_executable(path: Path, contents: bytes = b'#!/bin/sh\n') -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(contents)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _write_modulefile(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def test_should_raise_when_root_does_not_exist(tmp_path: Path) -> None:
    with pytest.raises(ModuleRootNotFoundError, match='does not exist'):
        scan_module_root(tmp_path / 'nonexistent')


def test_should_return_empty_list_when_root_has_no_package_directories(tmp_path: Path) -> None:
    assert scan_module_root(tmp_path) == []


def test_should_ignore_stray_files_directly_under_root(tmp_path: Path) -> None:
    (tmp_path / 'README').write_text('not a package\n')

    assert scan_module_root(tmp_path) == []


def test_should_ignore_a_package_directory_with_no_lua_files(tmp_path: Path) -> None:
    (tmp_path / 'blast' / 'notes.txt').parent.mkdir(parents=True)
    (tmp_path / 'blast' / 'notes.txt').write_text('hello\n')

    assert scan_module_root(tmp_path) == []


def test_should_parse_a_modulefile_with_direct_string_literal_prepend_path(tmp_path: Path) -> None:
    _write_modulefile(
        tmp_path / 'blast' / '2.15.0.lua',
        """
        prepend_path("PATH", "/apps/blast/2.15.0/bin")
        prepend_path("MANPATH", "/apps/blast/2.15.0/share/man")
        """,
    )
    bin_dir = tmp_path / 'apps_bin'
    _make_executable(bin_dir / 'blastn')
    # NOTE: prepend_path values point at wherever the modulefile says the
    # install lives; in this fixture that's a directory we don't separately
    # create, so PATH walking legitimately finds nothing there. The
    # direct-string-literal parsing itself is the thing under test here.

    packages = scan_module_root(tmp_path)

    assert len(packages) == 1
    package = packages[0]
    assert package.name == 'blast'
    assert len(package.versions) == 1
    version = package.versions[0]
    assert version.version == '2.15.0'
    assert version.modulefile == str(tmp_path / 'blast' / '2.15.0.lua')
    assert version.env['PATH'] == ['/apps/blast/2.15.0/bin']
    assert version.env['MANPATH'] == ['/apps/blast/2.15.0/share/man']


def test_should_resolve_pathjoin_using_a_local_root_variable(tmp_path: Path) -> None:
    prefix = tmp_path / 'apps' / 'blast' / '2.15.0'
    _make_executable(prefix / 'bin' / 'blastn')
    _make_executable(prefix / 'bin' / 'blastp')

    _write_modulefile(
        tmp_path / 'blast' / '2.15.0.lua',
        f"""
        local root = "{prefix}"
        prepend_path("PATH", pathJoin(root, "bin"))
        """,
    )

    packages = scan_module_root(tmp_path)

    version = packages[0].versions[0]
    assert version.prefix == str(prefix)
    assert version.env['PATH'] == [str(prefix / 'bin')]
    assert {binary.name for binary in version.binaries} == {'blastn', 'blastp'}


def test_should_resolve_pathjoin_assigned_to_a_second_local_variable(tmp_path: Path) -> None:
    prefix = tmp_path / 'apps' / 'blast' / '2.15.0'
    _make_executable(prefix / 'bin' / 'blastn')

    _write_modulefile(
        tmp_path / 'blast' / '2.15.0.lua',
        f"""
        local root = "{prefix}"
        local bindir = pathJoin(root, "bin")
        prepend_path("PATH", bindir)
        """,
    )

    packages = scan_module_root(tmp_path)

    version = packages[0].versions[0]
    assert version.env['PATH'] == [str(prefix / 'bin')]


def test_should_parse_setenv_lines_into_env(tmp_path: Path) -> None:
    prefix = tmp_path / 'apps' / 'blast' / '2.15.0'
    prefix.mkdir(parents=True)

    _write_modulefile(
        tmp_path / 'blast' / '2.15.0.lua',
        f"""
        local root = "{prefix}"
        setenv("BLAST_HOME", root)
        """,
    )

    packages = scan_module_root(tmp_path)

    version = packages[0].versions[0]
    assert version.env['BLAST_HOME'] == [str(prefix)]


def test_should_fall_back_prefix_to_modulefile_parent_when_no_root_variable(tmp_path: Path) -> None:
    _write_modulefile(tmp_path / 'blast' / '2.15.0.lua', 'prepend_path("PATH", "/opt/blast/bin")')

    packages = scan_module_root(tmp_path)

    version = packages[0].versions[0]
    assert version.prefix == str(tmp_path / 'blast')


@pytest.mark.parametrize(
    'modulefile_text',
    [
        'prepend_path("PATH", os.getenv("BLAST_ROOT") .. "/bin")',
        'local root = pathJoin(getenv("BASE"), "blast")\n'
        'prepend_path("PATH", pathJoin(root, "bin"))',
        'prepend_path("PATH", pathJoin())',
    ],
)
def test_should_log_and_skip_unparseable_prepend_path_expressions(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, modulefile_text: str
) -> None:
    _write_modulefile(tmp_path / 'blast' / '2.15.0.lua', modulefile_text)

    with caplog.at_level(logging.WARNING):
        packages = scan_module_root(tmp_path)

    version = packages[0].versions[0]
    assert 'PATH' not in version.env
    assert 'unparsed modulefile expression' in caplog.text


def test_should_log_and_skip_unparseable_local_pathjoin_assignment(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _write_modulefile(
        tmp_path / 'blast' / '2.15.0.lua',
        'local bindir = pathJoin(getenv("BASE"), "bin")\nprepend_path("PATH", bindir)',
    )

    with caplog.at_level(logging.WARNING):
        packages = scan_module_root(tmp_path)

    version = packages[0].versions[0]
    assert 'PATH' not in version.env
    assert 'unparsed modulefile expression' in caplog.text


def test_should_log_and_skip_unparseable_setenv_expression(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _write_modulefile(
        tmp_path / 'blast' / '2.15.0.lua',
        'setenv("BLAST_HOME", os.getenv("BASE"))',
    )

    with caplog.at_level(logging.WARNING):
        packages = scan_module_root(tmp_path)

    version = packages[0].versions[0]
    assert version.env == {}
    assert 'unparsed modulefile expression' in caplog.text


def test_should_find_executables_and_skip_non_executable_files_and_subdirectories(
    tmp_path: Path,
) -> None:
    bin_dir = tmp_path / 'apps' / 'bin'
    _make_executable(bin_dir / 'blastn')
    (bin_dir / 'README').write_text('not executable\n')
    (bin_dir / 'subdir').mkdir()

    _write_modulefile(
        tmp_path / 'blast' / '2.15.0.lua',
        f'prepend_path("PATH", "{bin_dir}")',
    )

    packages = scan_module_root(tmp_path)

    version = packages[0].versions[0]
    assert [binary.name for binary in version.binaries] == ['blastn']
    assert version.binaries[0].path == str(bin_dir / 'blastn')


def test_should_return_no_binaries_when_the_path_directory_does_not_exist(tmp_path: Path) -> None:
    _write_modulefile(
        tmp_path / 'blast' / '2.15.0.lua',
        'prepend_path("PATH", "/does/not/exist")',
    )

    packages = scan_module_root(tmp_path)

    assert packages[0].versions[0].binaries == []


def test_should_return_no_manpages_when_the_manpath_directory_does_not_exist(
    tmp_path: Path,
) -> None:
    _write_modulefile(
        tmp_path / 'blast' / '2.15.0.lua',
        'prepend_path("MANPATH", "/does/not/exist")',
    )

    packages = scan_module_root(tmp_path)

    assert packages[0].versions[0].manpages == []


def test_should_read_plain_and_gzipped_manpages_and_skip_unparseable_filenames(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    man_dir = tmp_path / 'apps' / 'share' / 'man'
    (man_dir / 'man1').mkdir(parents=True)
    (man_dir / 'man1' / 'blastn.1').write_text('.TH BLASTN 1\nplain roff\n')
    with gzip.open(man_dir / 'man1' / 'blastp.1.gz', 'wt') as gz_file:
        gz_file.write('.TH BLASTP 1\ngzipped roff\n')
    (man_dir / 'man1' / 'README').write_text('not a man page\n')
    (man_dir / 'notaman').mkdir()
    (man_dir / 'notaman' / 'ignored.1').write_text('should not be walked\n')

    _write_modulefile(
        tmp_path / 'blast' / '2.15.0.lua',
        f'prepend_path("MANPATH", "{man_dir}")',
    )

    with caplog.at_level(logging.WARNING):
        packages = scan_module_root(tmp_path)

    manpages = {page.name: page for page in packages[0].versions[0].manpages}
    assert manpages['blastn'].section == 1
    assert manpages['blastn'].roff == '.TH BLASTN 1\nplain roff\n'
    assert manpages['blastp'].section == 1
    assert manpages['blastp'].roff == '.TH BLASTP 1\ngzipped roff\n'
    assert 'README' not in manpages
    assert 'ignored' not in manpages
    assert 'unparseable man page filename' in caplog.text


def test_should_group_multiple_versions_under_the_same_package_sorted_by_version(
    tmp_path: Path,
) -> None:
    _write_modulefile(
        tmp_path / 'blast' / '2.15.0.lua', 'prepend_path("PATH", "/opt/blast-2.15.0/bin")'
    )
    _write_modulefile(
        tmp_path / 'blast' / '2.13.0.lua', 'prepend_path("PATH", "/opt/blast-2.13.0/bin")'
    )

    packages = scan_module_root(tmp_path)

    assert len(packages) == 1
    assert [version.version for version in packages[0].versions] == ['2.13.0', '2.15.0']


def test_should_ignore_non_lua_files_in_a_package_directory(tmp_path: Path) -> None:
    _write_modulefile(tmp_path / 'blast' / '2.15.0.lua', 'prepend_path("PATH", "/opt/blast/bin")')
    (tmp_path / 'blast' / '.version').write_text('2.15.0\n')

    packages = scan_module_root(tmp_path)

    assert len(packages[0].versions) == 1


def test_should_return_packages_sorted_by_name(tmp_path: Path) -> None:
    _write_modulefile(
        tmp_path / 'samtools' / '1.20.lua', 'prepend_path("PATH", "/opt/samtools/bin")'
    )
    _write_modulefile(tmp_path / 'blast' / '2.15.0.lua', 'prepend_path("PATH", "/opt/blast/bin")')

    packages = scan_module_root(tmp_path)

    assert [package.name for package in packages] == ['blast', 'samtools']


def test_should_handle_multiple_prepend_path_lines_for_the_same_variable(tmp_path: Path) -> None:
    _write_modulefile(
        tmp_path / 'blast' / '2.15.0.lua',
        """
        prepend_path("PATH", "/opt/blast/bin")
        prepend_path("PATH", "/opt/blast/scripts")
        """,
    )

    packages = scan_module_root(tmp_path)

    assert packages[0].versions[0].env['PATH'] == ['/opt/blast/bin', '/opt/blast/scripts']


def test_should_skip_blank_and_unrelated_lines_without_error(tmp_path: Path) -> None:
    _write_modulefile(
        tmp_path / 'blast' / '2.15.0.lua',
        """
        -- a comment
        help([[BLAST help text]])

        prepend_path("PATH", "/opt/blast/bin")
        """,
    )

    packages = scan_module_root(tmp_path)

    assert packages[0].versions[0].env['PATH'] == ['/opt/blast/bin']
