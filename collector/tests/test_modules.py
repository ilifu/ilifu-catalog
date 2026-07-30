"""Tests for scanning an lmod module root.

Two halves, deliberately. The *filesystem* half builds real trees under
`tmp_path` — real executables with real mode bits, a real gzipped man page —
because that behaviour is what is under test. The *lmod* half is a
`FakeLmodRuntime` returning canned `module show` text, so the suite runs where
lmod is not installed.

The canned text is copied from what real lmod actually emits (see the verbatim
fixtures below), which is the point: lmod resolves locals and `pathJoin` before
this module ever sees a line, so a fixture written in raw modulefile source
would be testing a format that never arrives.
"""

import gzip
import logging
import os
import stat
from pathlib import Path

import pytest

from ilifu_collector.lmod import FakeLmodRuntime, LmodQueryError, ModuleRecord
from ilifu_collector.modules import ModuleRootNotFoundError, scan_module_root

ROOT_NAME = 'modules'


def _make_executable(path: Path, contents: bytes = b'#!/bin/sh\n') -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(contents)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _root(tmp_path: Path) -> Path:
    root = tmp_path / ROOT_NAME
    root.mkdir(exist_ok=True)
    return root


def _runtime(
    root: Path,
    shown: dict[str, str],
    *,
    descriptions: dict[str, str] | None = None,
) -> FakeLmodRuntime:
    """A fake lmod that reports one module per entry in `shown`.

    `full_name` is `<package>/<version>`, and the modulefile path is derived
    the way a real root lays it out, so tests only have to state the rendered
    text they care about.
    """
    descriptions = descriptions or {}
    records = []
    for full_name in sorted(shown):
        name, _, version = full_name.rpartition('/')
        records.append(
            ModuleRecord(
                name=name,
                version=version,
                full_name=full_name,
                modulefile=str(root / name / f'{version}.lua'),
                description=descriptions.get(full_name),
            )
        )
    return FakeLmodRuntime(records={str(root): records}, shown=shown)


# `module show R/4.4.1` on the real cluster, verbatim. Every local the source
# modulefile declared (`r_dir`, `bin_dir`, `man_dir`) and every `pathJoin` is
# already resolved, and the quoting is lmod's, not the author's.
REAL_R_MODULEFILE = """----------------------------------------------------------------------------
   /software/modules/common/R/4.4.1.lua:
----------------------------------------------------------------------------
help([[This module configures R 4.4.1 for use
]])
whatis("Version: 4.4.1")
whatis("Keywords: R")
whatis("Description: R 4.4.1")
prepend_path("PATH","/software/common/R/4.4.1/bin")
prepend_path("LD_LIBRARY_PATH","/software/common/R/4.4.1/lib")
prepend_path("LIBRARY_PATH","/software/common/R/4.4.1/lib")
prepend_path("MANPATH","/software/common/R/4.4.1/share/man")
"""


def test_should_raise_when_root_does_not_exist(tmp_path: Path) -> None:
    with pytest.raises(ModuleRootNotFoundError, match='does not exist'):
        scan_module_root(tmp_path / 'nonexistent', _runtime(tmp_path, {}))


def test_should_return_empty_list_when_lmod_finds_no_modules(tmp_path: Path) -> None:
    root = _root(tmp_path)

    assert scan_module_root(root, _runtime(root, {})) == []


def test_should_read_every_path_variable_when_lmod_renders_a_real_modulefile(
    tmp_path: Path,
) -> None:
    root = _root(tmp_path)
    runtime = _runtime(root, {'R/4.4.1': REAL_R_MODULEFILE})

    packages = scan_module_root(root, runtime)

    version = packages[0].versions[0]
    assert version.version == '4.4.1'
    assert version.env == {
        'PATH': ['/software/common/R/4.4.1/bin'],
        'LD_LIBRARY_PATH': ['/software/common/R/4.4.1/lib'],
        'LIBRARY_PATH': ['/software/common/R/4.4.1/lib'],
        'MANPATH': ['/software/common/R/4.4.1/share/man'],
    }


def test_should_derive_the_prefix_from_the_bin_directory_on_path(tmp_path: Path) -> None:
    """The install prefix has to come from PATH; there is nothing else left.

    lmod resolves every local away before this module sees a line, so the
    old heuristic — look for a local named `root` — has nothing to inspect.
    It never worked anyway: `root` appears in none of the 187 modulefiles on
    the real cluster, which use `r_dir`, `python_dir` and the like.
    """
    root = _root(tmp_path)
    runtime = _runtime(root, {'R/4.4.1': REAL_R_MODULEFILE})

    packages = scan_module_root(root, runtime)

    assert packages[0].versions[0].prefix == '/software/common/R/4.4.1'


def test_should_use_the_path_entry_itself_as_the_prefix_when_it_is_not_a_bin_directory(
    tmp_path: Path,
) -> None:
    # Real: `git-lfs` and `gocryptfs` put their executables at the top of the
    # prefix rather than in a `bin` subdirectory.
    root = _root(tmp_path)
    runtime = _runtime(
        root, {'gocryptfs/2.6.1': 'prepend_path("PATH","/software/gocryptfs/2.6.1")'}
    )

    packages = scan_module_root(root, runtime)

    assert packages[0].versions[0].prefix == '/software/gocryptfs/2.6.1'


def test_should_fall_back_to_the_modulefile_directory_when_nothing_is_put_on_path(
    tmp_path: Path,
) -> None:
    root = _root(tmp_path)
    runtime = _runtime(root, {'blast/2.15.0': 'whatis("Description: blast")'})

    packages = scan_module_root(root, runtime)

    assert packages[0].versions[0].prefix == str(root / 'blast')


def test_should_inventory_the_wrappers_but_no_libraries_for_a_container_wrapper_module(
    tmp_path: Path,
) -> None:
    """A wrapper module is not an error, it just has less to inventory.

    Several real 'modules' — RStudio, python-ml — are shell scripts that
    invoke a `.sif`. Their PATH entry is a directory of wrappers, so those
    wrappers are genuinely the executables the module puts on PATH and are
    reported as such; but the derived prefix is that wrapper directory, which
    is correctly not an install prefix, so no library tree is found under it.
    Whatever R libraries live inside the image stay invisible until container
    roots are scanned for them, which is a separate piece of work.
    """
    root = _root(tmp_path)
    wrapper_dir = tmp_path / 'containers' / 'RStudio' / '2026.07.0-139-R4.6.1'
    _make_executable(wrapper_dir / 'R')
    _make_executable(wrapper_dir / 'Rscript')
    runtime = _runtime(root, {'R/RStudio2026.07': f'prepend_path("PATH","{wrapper_dir}")'})

    packages = scan_module_root(root, runtime)

    version = packages[0].versions[0]
    assert [binary.name for binary in version.binaries] == ['R', 'Rscript']
    assert version.prefix == str(wrapper_dir)
    assert version.libraries == []


def test_should_read_the_libraries_installed_under_the_derived_prefix(tmp_path: Path) -> None:
    """The prefix fix and the library scan are one feature, joined here.

    Deriving the prefix from PATH is what makes this reachable at all: the
    old fallback pointed at the modulefile's own directory, under which no
    install tree has ever existed.
    """
    root = _root(tmp_path)
    prefix = tmp_path / 'software' / 'R' / '4.4.1'
    (prefix / 'lib' / 'R' / 'library' / 'dplyr').mkdir(parents=True)
    (prefix / 'lib' / 'R' / 'library' / 'dplyr' / 'DESCRIPTION').write_text(
        'Package: dplyr\nVersion: 1.1.4\n'
    )
    runtime = _runtime(root, {'R/4.4.1': f'prepend_path("PATH","{prefix}/bin")'})

    packages = scan_module_root(root, runtime)

    version = packages[0].versions[0]
    assert version.prefix == str(prefix)
    assert [(lib.ecosystem, lib.name, lib.version) for lib in version.libraries] == [
        ('r', 'dplyr', '1.1.4')
    ]


def test_should_carry_no_libraries_when_the_prefix_holds_no_library_tree(tmp_path: Path) -> None:
    root = _root(tmp_path)
    runtime = _runtime(root, {'blast/2.15.0': 'prepend_path("PATH","/software/blast/bin")'})

    packages = scan_module_root(root, runtime)

    assert packages[0].versions[0].libraries == []


def test_should_read_setenv_lines_into_env(tmp_path: Path) -> None:
    root = _root(tmp_path)
    # Real: lmod emits `setenv` with no space after the comma, whatever the
    # source modulefile wrote.
    runtime = _runtime(root, {'blast/2.15.0': 'setenv("BLAST_HOME","/software/blast/2.15.0")'})

    packages = scan_module_root(root, runtime)

    assert packages[0].versions[0].env['BLAST_HOME'] == ['/software/blast/2.15.0']


def test_should_ignore_directives_that_appear_inside_a_help_block(tmp_path: Path) -> None:
    """Help text is prose, and prose is not configuration.

    One real modulefile's help block explains how to run `pip install`; a
    line-by-line parser that did not skip the block would be one plausible
    sentence away from inventing an environment variable.
    """
    root = _root(tmp_path)
    shown = (
        'help([[This module explains things.\n'
        'For example you might run:\n'
        '  setenv("NOT_REAL","nope")\n'
        '  prepend_path("PATH","/not/real")\n'
        ']])\n'
        'prepend_path("PATH","/software/blast/2.15.0/bin")\n'
    )
    runtime = _runtime(root, {'blast/2.15.0': shown})

    packages = scan_module_root(root, runtime)

    version = packages[0].versions[0]
    assert version.env == {'PATH': ['/software/blast/2.15.0/bin']}


def test_should_resume_parsing_after_a_single_line_help_block(tmp_path: Path) -> None:
    root = _root(tmp_path)
    shown = 'help([[one liner]])\nprepend_path("PATH","/software/blast/bin")\n'
    runtime = _runtime(root, {'blast/2.15.0': shown})

    packages = scan_module_root(root, runtime)

    assert packages[0].versions[0].env['PATH'] == ['/software/blast/bin']


def test_should_skip_the_module_and_warn_when_lmod_cannot_render_its_modulefile(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """One broken modulefile must not cost the whole root.

    `module show` fails for reasons local to a single file — a lua error, a
    `load()` of something no longer installed — and a root's entire catalogue
    is far too much to lose to one of them.
    """
    root = _root(tmp_path)
    runtime = FakeLmodRuntime(
        records={
            str(root): [
                ModuleRecord(
                    name='broken',
                    version='1.0',
                    full_name='broken/1.0',
                    modulefile=str(root / 'broken' / '1.0.lua'),
                ),
                ModuleRecord(
                    name='blast',
                    version='2.15.0',
                    full_name='blast/2.15.0',
                    modulefile=str(root / 'blast' / '2.15.0.lua'),
                ),
            ]
        },
        shown={'blast/2.15.0': 'prepend_path("PATH","/software/blast/bin")'},
    )

    with caplog.at_level(logging.WARNING):
        packages = scan_module_root(root, runtime)

    assert [package.name for package in packages] == ['blast']
    assert 'could not read modulefile' in caplog.text


def test_should_take_the_package_blurb_from_the_module_description(tmp_path: Path) -> None:
    root = _root(tmp_path)
    runtime = _runtime(
        root,
        {'R/4.4.1': REAL_R_MODULEFILE},
        descriptions={'R/4.4.1': 'R 4.4.1'},
    )

    packages = scan_module_root(root, runtime)

    assert packages[0].blurb == 'R 4.4.1'


def test_should_carry_no_blurb_when_no_version_declares_a_description(tmp_path: Path) -> None:
    root = _root(tmp_path)
    runtime = _runtime(root, {'blast/2.15.0': 'prepend_path("PATH","/software/blast/bin")'})

    packages = scan_module_root(root, runtime)

    assert packages[0].blurb is None


def test_should_find_executables_and_skip_non_executable_files_and_subdirectories(
    tmp_path: Path,
) -> None:
    root = _root(tmp_path)
    bin_dir = tmp_path / 'apps' / 'bin'
    _make_executable(bin_dir / 'blastn')
    (bin_dir / 'README').write_text('not executable\n')
    (bin_dir / 'subdir').mkdir()
    runtime = _runtime(root, {'blast/2.15.0': f'prepend_path("PATH","{bin_dir}")'})

    packages = scan_module_root(root, runtime)

    version = packages[0].versions[0]
    assert [binary.name for binary in version.binaries] == ['blastn']
    assert version.binaries[0].path == str(bin_dir / 'blastn')


def test_should_return_no_binaries_when_the_path_directory_does_not_exist(tmp_path: Path) -> None:
    root = _root(tmp_path)
    runtime = _runtime(root, {'blast/2.15.0': 'prepend_path("PATH","/does/not/exist")'})

    packages = scan_module_root(root, runtime)

    assert packages[0].versions[0].binaries == []


def test_should_return_no_manpages_when_the_manpath_directory_does_not_exist(
    tmp_path: Path,
) -> None:
    root = _root(tmp_path)
    runtime = _runtime(root, {'blast/2.15.0': 'prepend_path("MANPATH","/does/not/exist")'})

    packages = scan_module_root(root, runtime)

    assert packages[0].versions[0].manpages == []


def test_should_read_plain_and_gzipped_manpages_and_skip_unparseable_filenames(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    root = _root(tmp_path)
    man_dir = tmp_path / 'apps' / 'share' / 'man'
    (man_dir / 'man1').mkdir(parents=True)
    (man_dir / 'man1' / 'blastn.1').write_text('.TH BLASTN 1\nplain roff\n')
    with gzip.open(man_dir / 'man1' / 'blastp.1.gz', 'wt') as gz_file:
        gz_file.write('.TH BLASTP 1\ngzipped roff\n')
    (man_dir / 'man1' / 'README').write_text('not a man page\n')
    (man_dir / 'notaman').mkdir()
    (man_dir / 'notaman' / 'ignored.1').write_text('should not be walked\n')
    runtime = _runtime(root, {'blast/2.15.0': f'prepend_path("MANPATH","{man_dir}")'})

    with caplog.at_level(logging.WARNING):
        packages = scan_module_root(root, runtime)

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
    root = _root(tmp_path)
    runtime = _runtime(
        root,
        {
            'blast/2.15.0': 'prepend_path("PATH","/opt/blast-2.15.0/bin")',
            'blast/2.13.0': 'prepend_path("PATH","/opt/blast-2.13.0/bin")',
        },
    )

    packages = scan_module_root(root, runtime)

    assert len(packages) == 1
    assert [version.version for version in packages[0].versions] == ['2.13.0', '2.15.0']


def test_should_return_packages_sorted_by_name(tmp_path: Path) -> None:
    root = _root(tmp_path)
    runtime = _runtime(
        root,
        {
            'samtools/1.20': 'prepend_path("PATH","/opt/samtools/bin")',
            'blast/2.15.0': 'prepend_path("PATH","/opt/blast/bin")',
        },
    )

    packages = scan_module_root(root, runtime)

    assert [package.name for package in packages] == ['blast', 'samtools']


def test_should_handle_multiple_prepend_path_lines_for_the_same_variable(tmp_path: Path) -> None:
    root = _root(tmp_path)
    shown = 'prepend_path("PATH","/opt/blast/bin")\nprepend_path("PATH","/opt/blast/scripts")\n'
    runtime = _runtime(root, {'blast/2.15.0': shown})

    packages = scan_module_root(root, runtime)

    assert packages[0].versions[0].env['PATH'] == ['/opt/blast/bin', '/opt/blast/scripts']


def test_should_skip_comments_whatis_and_load_lines_without_error(tmp_path: Path) -> None:
    root = _root(tmp_path)
    shown = (
        '-- a comment\n'
        'whatis("Keywords: R, RStudio")\n'
        'load("singularity")\n'
        '\n'
        'prepend_path("PATH","/opt/blast/bin")\n'
    )
    runtime = _runtime(root, {'blast/2.15.0': shown})

    packages = scan_module_root(root, runtime)

    assert packages[0].versions[0].env == {'PATH': ['/opt/blast/bin']}


def test_should_raise_from_the_fake_when_a_module_was_never_configured(tmp_path: Path) -> None:
    root = _root(tmp_path)

    with pytest.raises(LmodQueryError):
        _runtime(root, {}).show(root, 'blast/2.15.0')


class TestDirectiveShapesBeyondTwoArgumentPrependPath:
    """lmod renders more shapes than `prepend_path("VAR","value")`.

    The rewrite that moved reading to `module show` narrowed the parser to two
    regexes, which is the point of it — but narrowing it to *one* directive
    reintroduces the fault that motivated the rewrite. A modulefile that says
    something slightly outside what the regex expects records no binaries and
    no man pages, and says nothing while doing it.

    `append_path` is the same directive with the other insertion end, and
    appending `MANPATH` is ordinary practice. The third argument is lmod's
    delimiter override, which appears whenever a variable is not
    colon-separated.
    """

    def test_should_read_a_manpath_a_module_appends_rather_than_prepends(
        self, tmp_path: Path
    ) -> None:
        root = _root(tmp_path)
        man_dir = tmp_path / 'share' / 'man' / 'man1'
        man_dir.mkdir(parents=True)
        (man_dir / 'demo.1').write_text('.TH DEMO 1\n')
        runtime = _runtime(root, {'demo/1.0': f'append_path("MANPATH","{man_dir.parent}")'})

        packages = scan_module_root(root, runtime)

        version = packages[0].versions[0]
        assert version.env['MANPATH'] == [str(man_dir.parent)]
        assert [page.name for page in version.manpages] == ['demo']

    def test_should_find_executables_a_module_appends_to_path(self, tmp_path: Path) -> None:
        root = _root(tmp_path)
        bin_dir = tmp_path / 'software' / 'demo' / '1.0' / 'bin'
        _make_executable(bin_dir / 'demo')
        runtime = _runtime(root, {'demo/1.0': f'append_path("PATH","{bin_dir}")'})

        packages = scan_module_root(root, runtime)

        version = packages[0].versions[0]
        assert [binary.name for binary in version.binaries] == ['demo']
        assert version.prefix == str(bin_dir.parent)

    def test_should_read_a_directive_carrying_an_explicit_delimiter(self, tmp_path: Path) -> None:
        # Real: lmod writes the third argument whenever the variable is not
        # colon-separated, and for `CPATH`/`PKG_CONFIG_PATH` on some sites
        # even when it is.
        root = _root(tmp_path)
        runtime = _runtime(root, {'demo/1.0': 'prepend_path("CPATH","/software/demo/include",":")'})

        packages = scan_module_root(root, runtime)

        assert packages[0].versions[0].env['CPATH'] == ['/software/demo/include']

    def test_should_read_a_value_a_module_pushes_rather_than_sets(self, tmp_path: Path) -> None:
        # `pushenv` is `setenv` that remembers the old value so `module
        # unload` can restore it. For a scan the distinction is irrelevant —
        # both state what the loaded environment holds — but a parser that
        # only knows `setenv` drops the variable entirely.
        root = _root(tmp_path)
        runtime = _runtime(root, {'demo/1.0': 'pushenv("DEMO_HOME","/software/demo/1.0")'})

        packages = scan_module_root(root, runtime)

        assert packages[0].versions[0].env['DEMO_HOME'] == ['/software/demo/1.0']


def _raising_for(attribute: str, target: Path, error: OSError):
    """Make one `Path` method raise for exactly one path, unchanged elsewhere.

    Blanket-patching the method would make every directory in the scan
    unreadable, which proves only that an empty tree yields an empty result.
    What has to be shown is the opposite: that the *rest* of the scan
    survives, and that the loss is confined to the one unreadable place.
    """
    original = getattr(Path, attribute)

    def _maybe_raise(self: Path, *args: object, **kwargs: object) -> object:
        if self == target:
            raise error
        return original(self, *args, **kwargs)

    return _maybe_raise


class TestUnreadableDirectories:
    """One EACCES must cost one directory, not the whole root.

    `libraries.py` was already built this way; the PATH and MANPATH walks were
    not, so a single unreadable directory on shared cluster storage took down
    a ~1400-package scan from a line that reads like a boolean test. These
    force the error rather than using `chmod(0o000)`, so they exercise the
    same branches whatever user runs the suite — the documented container
    recipe runs as root, where a permission fixture silently proves nothing.
    """

    def test_should_warn_and_keep_the_rest_when_a_path_directory_cannot_be_listed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        root = _root(tmp_path)
        locked_dir = tmp_path / 'locked' / 'bin'
        readable_dir = tmp_path / 'readable' / 'bin'
        _make_executable(locked_dir / 'hidden')
        _make_executable(readable_dir / 'visible')
        runtime = _runtime(
            root,
            {
                'locked/1.0': f'prepend_path("PATH","{locked_dir}")',
                'readable/1.0': f'prepend_path("PATH","{readable_dir}")',
            },
        )
        monkeypatch.setattr(
            Path, 'glob', _raising_for('glob', locked_dir, PermissionError('Permission denied'))
        )

        packages = scan_module_root(root, runtime)

        by_name = {package.name: package for package in packages}
        assert by_name['locked'].versions[0].binaries == []
        assert [b.name for b in by_name['readable'].versions[0].binaries] == ['visible']
        assert 'could not list' in caplog.text

    def test_should_warn_and_keep_the_rest_when_an_executable_cannot_be_stat_ed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        # `Path.is_file()` swallows ENOENT and ENOTDIR but lets EACCES
        # through, so the ordinary "is this a file" test raises from inside an
        # unreadable directory.
        root = _root(tmp_path)
        bin_dir = tmp_path / 'demo' / 'bin'
        _make_executable(bin_dir / 'locked')
        _make_executable(bin_dir / 'readable')
        runtime = _runtime(root, {'demo/1.0': f'prepend_path("PATH","{bin_dir}")'})
        monkeypatch.setattr(
            Path,
            'is_file',
            _raising_for('is_file', bin_dir / 'locked', PermissionError('Permission denied')),
        )

        packages = scan_module_root(root, runtime)

        assert [b.name for b in packages[0].versions[0].binaries] == ['readable']
        assert 'could not read' in caplog.text

    def test_should_warn_and_keep_the_rest_when_a_man_section_cannot_be_listed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        root = _root(tmp_path)
        man_dir = tmp_path / 'demo' / 'share' / 'man'
        (man_dir / 'man1').mkdir(parents=True)
        (man_dir / 'man8').mkdir(parents=True)
        (man_dir / 'man1' / 'visible.1').write_text('.TH VISIBLE 1\n')
        (man_dir / 'man8' / 'hidden.8').write_text('.TH HIDDEN 8\n')
        runtime = _runtime(root, {'demo/1.0': f'prepend_path("MANPATH","{man_dir}")'})
        monkeypatch.setattr(
            Path,
            'glob',
            _raising_for('glob', man_dir / 'man8', PermissionError('Permission denied')),
        )

        packages = scan_module_root(root, runtime)

        assert [page.name for page in packages[0].versions[0].manpages] == ['visible']
        assert 'could not list' in caplog.text

    def test_should_warn_and_keep_the_rest_when_a_man_page_cannot_be_read(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        root = _root(tmp_path)
        man_dir = tmp_path / 'demo' / 'share' / 'man'
        (man_dir / 'man1').mkdir(parents=True)
        (man_dir / 'man1' / 'locked.1').write_text('.TH LOCKED 1\n')
        (man_dir / 'man1' / 'readable.1').write_text('.TH READABLE 1\n')
        runtime = _runtime(root, {'demo/1.0': f'prepend_path("MANPATH","{man_dir}")'})
        monkeypatch.setattr(
            Path,
            'read_text',
            _raising_for(
                'read_text', man_dir / 'man1' / 'locked.1', PermissionError('Permission denied')
            ),
        )

        packages = scan_module_root(root, runtime)

        assert [page.name for page in packages[0].versions[0].manpages] == ['readable']
        assert 'could not read' in caplog.text

    @pytest.mark.skipif(os.geteuid() == 0, reason='root ignores file permissions')
    def test_should_keep_scanning_when_a_real_directory_is_locked(self, tmp_path: Path) -> None:
        """The same thing again with real permissions rather than a stub.

        Worth the overlap: it is the only check that the errors caught above
        are the ones a real EACCES actually raises, at the call sites where it
        actually raises them.
        """
        root = _root(tmp_path)
        locked_dir = tmp_path / 'locked' / 'bin'
        readable_dir = tmp_path / 'readable' / 'bin'
        _make_executable(locked_dir / 'hidden')
        _make_executable(readable_dir / 'visible')
        runtime = _runtime(
            root,
            {
                'locked/1.0': f'prepend_path("PATH","{locked_dir}")',
                'readable/1.0': f'prepend_path("PATH","{readable_dir}")',
            },
        )
        locked_dir.chmod(0o000)
        try:
            packages = scan_module_root(root, runtime)
        finally:
            locked_dir.chmod(stat.S_IRWXU)

        by_name = {package.name: package for package in packages}
        assert by_name['locked'].versions[0].binaries == []
        assert [b.name for b in by_name['readable'].versions[0].binaries] == ['visible']


def test_should_skip_a_subdirectory_sitting_inside_a_man_section(tmp_path: Path) -> None:
    """A man section directory is not guaranteed to hold only files.

    Real man trees carry per-locale subdirectories, and some packages leave a
    stray directory in `man1`. Handing one to the filename parser would log
    it as an unparseable man page on every scan.
    """
    root = _root(tmp_path)
    man_dir = tmp_path / 'demo' / 'share' / 'man'
    (man_dir / 'man1' / 'subdir').mkdir(parents=True)
    (man_dir / 'man1' / 'demo.1').write_text('.TH DEMO 1\n')
    runtime = _runtime(root, {'demo/1.0': f'prepend_path("MANPATH","{man_dir}")'})

    packages = scan_module_root(root, runtime)

    assert [page.name for page in packages[0].versions[0].manpages] == ['demo']


def test_should_report_no_libraries_when_the_derived_prefix_is_the_system(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A module that adds `/usr/local/bin` does not own `/usr/local`'s libraries.

    The prefix is derived from PATH, and `/usr/local/bin` derives
    `/usr/local` — under which sits the host's own Python and R. Scanning it
    would attribute hundreds of the machine's libraries to a module that
    ships none, and would report the same set for every module that touches
    a system directory.
    """
    root = _root(tmp_path)
    scanned: list[Path] = []
    monkeypatch.setattr(
        'ilifu_collector.modules.scan_libraries', lambda prefix: scanned.append(prefix) or []
    )
    runtime = _runtime(root, {'demo/1.0': 'prepend_path("PATH","/usr/local/bin")'})

    packages = scan_module_root(root, runtime)

    assert packages[0].versions[0].prefix == '/usr/local'
    assert packages[0].versions[0].libraries == []
    assert scanned == []


def test_should_still_scan_libraries_for_a_prefix_that_merely_starts_with_usr(
    tmp_path: Path,
) -> None:
    # `/usr/local/software/R/4.4.1` is a real install prefix that happens to
    # live under `/usr`. The guard is an exact set of system roots, not a
    # prefix test, precisely so this keeps working.
    root = _root(tmp_path)
    prefix = tmp_path / 'usr' / 'local' / 'software' / 'R' / '4.4.1'
    (prefix / 'lib' / 'R' / 'library' / 'dplyr').mkdir(parents=True)
    (prefix / 'lib' / 'R' / 'library' / 'dplyr' / 'DESCRIPTION').write_text(
        'Package: dplyr\nVersion: 1.1.4\n'
    )
    runtime = _runtime(root, {'R/4.4.1': f'prepend_path("PATH","{prefix}/bin")'})

    packages = scan_module_root(root, runtime)

    assert [library.name for library in packages[0].versions[0].libraries] == ['dplyr']
