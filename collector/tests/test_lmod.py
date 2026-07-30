"""Tests for the lmod seam: module enumeration and `module show`.

`RealLmodRuntime` is exercised with `subprocess.run` stubbed out, the same
way `test_runtime.py` treats apptainer — the assertions are about the exact
argv and environment, because those are what a canned response cannot check.
`FakeLmodRuntime` gets its own tests only where its failure shape has to match
the real one, since everything else about it is exercised by `test_modules.py`.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from unittest.mock import Mock

import pytest

from ilifu_collector.lmod import (
    FakeLmodRuntime,
    LmodNotAvailableError,
    LmodQueryError,
    ModuleRecord,
    RealLmodRuntime,
    find_lmod,
)
from ilifu_collector.modules import scan_module_root

ROOT = Path('/software/modules/common')

SPIDER_JSON = {
    'R': {
        '/software/modules/common/R/4.4.1.lua': {
            'fullName': 'R/4.4.1',
            'Version': '4.4.1',
            'Description': 'R 4.4.1',
            'mpath': '/software/modules/common',
            'hidden': False,
        },
        '/software/modules/common/R/4.3.3.lua': {
            'fullName': 'R/4.3.3',
            'Version': '4.3.3',
            'Description': 'R 4.3.3',
            'mpath': '/software/modules/common',
            'hidden': False,
        },
    },
    'python': {
        '/software/modules/common/python/3.13.2.lua': {
            'fullName': 'python/3.13.2',
            'Version': '3.13.2',
            'Description': 'Python 3.13.2',
            'mpath': '/software/modules/common',
            'hidden': False,
        },
    },
}


def _completed(
    stdout: str = '', stderr: str = '', returncode: int = 0
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


class TestFindLmod:
    def test_should_use_the_environment_variables_when_lmod_exports_them(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv('LMOD_CMD', '/opt/lmod/lmod/lmod/libexec/lmod')
        monkeypatch.setenv('LMOD_DIR', '/opt/lmod/lmod/lmod/libexec')

        location = find_lmod()

        assert location.lmod_cmd == '/opt/lmod/lmod/lmod/libexec/lmod'
        assert location.spider_cmd == '/opt/lmod/lmod/lmod/libexec/spider'

    def test_should_fall_back_to_the_path_when_the_variables_are_unset(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # `module` is a shell function, so it is never on PATH — but the `lmod`
        # binary the function calls usually is, and a login shell that sourced
        # lmod's init exports neither variable to a non-interactive subprocess.
        monkeypatch.delenv('LMOD_CMD', raising=False)
        monkeypatch.delenv('LMOD_DIR', raising=False)
        monkeypatch.setattr('ilifu_collector.lmod.shutil.which', lambda _: '/usr/bin/lmod')

        location = find_lmod()

        assert location.lmod_cmd == '/usr/bin/lmod'
        assert location.spider_cmd == '/usr/bin/spider'

    def test_should_raise_when_lmod_cannot_be_found_at_all(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv('LMOD_CMD', raising=False)
        monkeypatch.delenv('LMOD_DIR', raising=False)
        monkeypatch.setattr('ilifu_collector.lmod.shutil.which', lambda _: None)

        with pytest.raises(LmodNotAvailableError, match='LMOD_CMD'):
            find_lmod()


class TestRealLmodRuntimeListModules:
    @pytest.fixture(autouse=True)
    def _lmod_on_path(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv('LMOD_CMD', '/opt/lmod/libexec/lmod')
        monkeypatch.setenv('LMOD_DIR', '/opt/lmod/libexec')

    def test_should_ask_spider_for_json_scoped_to_the_root(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        run_mock = Mock(return_value=_completed(stdout=json.dumps(SPIDER_JSON)))
        monkeypatch.setattr(subprocess, 'run', run_mock)

        RealLmodRuntime().list_modules(ROOT)

        assert run_mock.call_args.args[0] == [
            '/opt/lmod/libexec/spider',
            '-o',
            'spider-json',
            str(ROOT),
        ]

    def test_should_return_one_record_per_modulefile(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            subprocess, 'run', Mock(return_value=_completed(stdout=json.dumps(SPIDER_JSON)))
        )

        records = RealLmodRuntime().list_modules(ROOT)

        assert records == [
            ModuleRecord(
                name='R',
                version='4.3.3',
                full_name='R/4.3.3',
                modulefile='/software/modules/common/R/4.3.3.lua',
                description='R 4.3.3',
            ),
            ModuleRecord(
                name='R',
                version='4.4.1',
                full_name='R/4.4.1',
                modulefile='/software/modules/common/R/4.4.1.lua',
                description='R 4.4.1',
            ),
            ModuleRecord(
                name='python',
                version='3.13.2',
                full_name='python/3.13.2',
                modulefile='/software/modules/common/python/3.13.2.lua',
                description='Python 3.13.2',
            ),
        ]

    def test_should_split_the_name_on_the_last_slash_when_a_version_is_a_word(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Real: `rfmix/default`, `bwa/github`, `micromamba/default`.
        spider = {
            'rfmix': {
                '/software/modules/bio/rfmix/default.lua': {
                    'fullName': 'rfmix/default',
                    'Version': 'default',
                    'mpath': str(ROOT),
                    'hidden': False,
                }
            }
        }
        monkeypatch.setattr(
            subprocess, 'run', Mock(return_value=_completed(stdout=json.dumps(spider)))
        )

        records = RealLmodRuntime().list_modules(ROOT)

        assert (records[0].name, records[0].version) == ('rfmix', 'default')

    def test_should_skip_a_module_belonging_to_a_different_root(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A snapshot is per root, and spider reports whatever MODULEPATH holds.

        Without this filter a module visible from another root would be
        uploaded under this one, and the diff engine — which scopes removals
        to a single root — would then keep resurrecting it.
        """
        spider = {
            'lmod': {
                '/opt/lmod/modulefiles/Core/lmod.lua': {
                    'fullName': 'lmod/8.7',
                    'Version': '8.7',
                    'mpath': '/opt/lmod/modulefiles/Core',
                    'hidden': False,
                }
            }
        }
        monkeypatch.setattr(
            subprocess, 'run', Mock(return_value=_completed(stdout=json.dumps(spider)))
        )

        assert RealLmodRuntime().list_modules(ROOT) == []

    def test_should_warn_when_the_root_filter_rejects_every_module_spider_found(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """An empty result from a non-empty index is a wipe, not a scan.

        The `mpath` filter is an exact string comparison against a path an
        operator typed into the admin screen. If lmod reports the path in any
        other form — the most plausible being a resolved symlink — every
        module is rejected, `scan_module_root` returns nothing, and the
        server's `_remove_absent` deletes the root's entire catalogue while
        the collector prints `snapshot accepted`.

        The filter is right; the silence is not. Naming a rejected `mpath`
        beside the root turns an unexplained wipe into one line that says
        exactly which two strings failed to match.
        """
        spider = {
            'R': {
                '/software/modules/common/R/4.4.1.lua': {
                    'fullName': 'R/4.4.1',
                    'Version': '4.4.1',
                    # What lmod reports when the registered root is a symlink.
                    'mpath': '/idia/software/modules/common',
                    'hidden': False,
                }
            }
        }
        monkeypatch.setattr(
            subprocess, 'run', Mock(return_value=_completed(stdout=json.dumps(spider)))
        )

        assert RealLmodRuntime().list_modules(ROOT) == []
        assert '/idia/software/modules/common' in caplog.text
        assert str(ROOT) in caplog.text

    def test_should_stay_quiet_when_the_root_genuinely_holds_no_modules(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        # An empty root is not a mismatch, and warning about it would train
        # whoever reads these logs to ignore the warning that matters.
        monkeypatch.setattr(subprocess, 'run', Mock(return_value=_completed(stdout='{}')))

        assert RealLmodRuntime().list_modules(ROOT) == []
        assert caplog.text == ''

    def test_should_skip_a_module_lmod_marks_hidden(self, monkeypatch: pytest.MonkeyPatch) -> None:
        spider = {
            'internal': {
                '/software/modules/common/internal/1.0.lua': {
                    'fullName': 'internal/1.0',
                    'Version': '1.0',
                    'mpath': str(ROOT),
                    'hidden': True,
                }
            }
        }
        monkeypatch.setattr(
            subprocess, 'run', Mock(return_value=_completed(stdout=json.dumps(spider)))
        )

        assert RealLmodRuntime().list_modules(ROOT) == []

    def test_should_carry_no_description_when_the_modulefile_declares_none(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        spider = {
            'zstd': {
                '/software/modules/common/zstd/1.5.5.lua': {
                    'fullName': 'zstd/1.5.5',
                    'Version': '1.5.5',
                    'mpath': str(ROOT),
                    'hidden': False,
                }
            }
        }
        monkeypatch.setattr(
            subprocess, 'run', Mock(return_value=_completed(stdout=json.dumps(spider)))
        )

        assert RealLmodRuntime().list_modules(ROOT)[0].description is None

    def test_should_raise_when_spider_exits_nonzero(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            subprocess,
            'run',
            Mock(return_value=_completed(returncode=1, stderr='no such directory')),
        )

        with pytest.raises(LmodQueryError, match='no such directory'):
            RealLmodRuntime().list_modules(ROOT)

    def test_should_raise_when_spider_emits_something_other_than_json(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            subprocess, 'run', Mock(return_value=_completed(stdout='not json at all'))
        )

        with pytest.raises(LmodQueryError, match='could not parse'):
            RealLmodRuntime().list_modules(ROOT)

    def test_should_raise_when_spider_never_returns(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            subprocess,
            'run',
            Mock(side_effect=subprocess.TimeoutExpired(cmd='spider', timeout=60)),
        )

        with pytest.raises(LmodQueryError, match='timed out'):
            RealLmodRuntime().list_modules(ROOT)


class TestRealLmodRuntimeShow:
    @pytest.fixture(autouse=True)
    def _lmod_on_path(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv('LMOD_CMD', '/opt/lmod/libexec/lmod')
        monkeypatch.setenv('LMOD_DIR', '/opt/lmod/libexec')

    def test_should_invoke_lmod_with_modulepath_scoped_to_the_root(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """MODULEPATH is set to exactly this root, which does two jobs.

        `module show` resolves a `name/version`, never a file path, so a name
        present under two roots would otherwise resolve by MODULEPATH
        precedence — silently showing the wrong root's modulefile. Narrowing
        it to one root makes the resolution unambiguous.
        """
        run_mock = Mock(return_value=_completed(stderr='prepend_path("PATH","/x/bin")\n'))
        monkeypatch.setattr(subprocess, 'run', run_mock)

        RealLmodRuntime().show(ROOT, 'R/4.4.1')

        assert run_mock.call_args.args[0] == ['/opt/lmod/libexec/lmod', 'bash', 'show', 'R/4.4.1']
        assert run_mock.call_args.kwargs['env']['MODULEPATH'] == str(ROOT)

    def test_should_return_stderr_because_that_is_where_lmod_writes_the_modulefile(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # stdout carries shell `export` statements for `eval`; the rendered
        # modulefile goes to stderr. Reading the wrong stream yields a
        # base64 module table and no directives at all.
        monkeypatch.setattr(
            subprocess,
            'run',
            Mock(
                return_value=_completed(
                    stdout='MODULEPATH=/x; export MODULEPATH;',
                    stderr='prepend_path("PATH","/software/common/R/4.4.1/bin")\n',
                )
            ),
        )

        shown = RealLmodRuntime().show(ROOT, 'R/4.4.1')

        assert shown == 'prepend_path("PATH","/software/common/R/4.4.1/bin")\n'

    def test_should_strip_the_banner_lmod_prints_above_the_modulefile(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        banner = (
            '-' * 76 + '\n'
            '   /software/modules/common/R/4.4.1.lua:\n' + '-' * 76 + '\n'
            'whatis("Description: R 4.4.1")\n'
        )
        monkeypatch.setattr(subprocess, 'run', Mock(return_value=_completed(stderr=banner)))

        shown = RealLmodRuntime().show(ROOT, 'R/4.4.1')

        assert shown == 'whatis("Description: R 4.4.1")\n'

    def test_should_raise_when_lmod_cannot_find_the_module(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            subprocess,
            'run',
            Mock(
                return_value=_completed(
                    returncode=1, stderr='Lmod Warning: Failed to find the following module(s)'
                )
            ),
        )

        with pytest.raises(LmodQueryError, match='Failed to find'):
            RealLmodRuntime().show(ROOT, 'nope/1.0')

    def test_should_raise_when_show_never_returns(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            subprocess, 'run', Mock(side_effect=subprocess.TimeoutExpired(cmd='lmod', timeout=60))
        )

        with pytest.raises(LmodQueryError, match='timed out'):
            RealLmodRuntime().show(ROOT, 'R/4.4.1')


@pytest.mark.skipif(
    os.environ.get('LMOD_CMD') is None and shutil.which('lmod') is None,
    reason='lmod is not installed on this host',
)
class TestAgainstRealLmod:
    """The one test that runs lmod for real, against a root built here.

    Everything else in this file asserts what the collector *sends* to lmod.
    Only this asserts what lmod sends back — the two traps the fakes cannot
    catch, because a fake reproduces whatever the fixture author believed:
    that the rendered modulefile arrives on stderr rather than stdout, and
    that `module show` resolves locals and `pathJoin` before we see them.
    """

    @pytest.fixture
    def real_root(self, tmp_path: Path) -> Path:
        root = tmp_path / 'modules'
        (root / 'demo').mkdir(parents=True)
        # Written the way real ilifu modulefiles are — a local, pathJoin, and
        # single-quoted directive names — precisely because none of that must
        # survive to the parser.
        (root / 'demo' / '1.0.lua').write_text(
            'local demo_dir = "/software/demo/1.0"\n'
            'local bin_dir = pathJoin(demo_dir, "bin")\n'
            "whatis('Description: Demo 1.0')\n"
            "prepend_path('PATH', bin_dir)\n"
            "prepend_path('MANPATH', pathJoin(demo_dir, 'share/man'))\n"
        )
        return root

    def test_should_enumerate_a_root_when_lmod_is_installed(self, real_root: Path) -> None:
        records = RealLmodRuntime().list_modules(real_root)

        assert [(record.name, record.version) for record in records] == [('demo', '1.0')]
        assert records[0].description == 'Demo 1.0'

    def test_should_render_a_modulefile_with_every_local_and_pathjoin_resolved(
        self, real_root: Path
    ) -> None:
        shown = RealLmodRuntime().show(real_root, 'demo/1.0')

        # Double-quoted, absolute, no local in sight — although the source
        # used single quotes, a local and two pathJoin calls.
        assert 'prepend_path("PATH","/software/demo/1.0/bin")' in shown
        assert 'prepend_path("MANPATH","/software/demo/1.0/share/man")' in shown
        assert 'pathJoin' not in shown
        assert 'demo_dir' not in shown

    def test_should_scan_a_real_root_end_to_end_through_the_module_scanner(
        self, real_root: Path
    ) -> None:
        packages = scan_module_root(real_root, RealLmodRuntime())

        version = packages[0].versions[0]
        assert packages[0].name == 'demo'
        assert version.env['PATH'] == ['/software/demo/1.0/bin']
        assert version.env['MANPATH'] == ['/software/demo/1.0/share/man']
        assert version.prefix == '/software/demo/1.0'


class TestDecodingUnderAnAsciiLocale:
    """`module show` output must be decoded as UTF-8, not as the machine's locale.

    `subprocess.run(text=True)` with no `encoding=` decodes using
    `locale.getencoding()` and `errors='strict'`. Under `LANG=C` that is
    ASCII, so a single accented character anywhere in a modulefile — a
    `whatis()` naming an author, a help block — raises `UnicodeDecodeError`
    from *inside* `subprocess.run`. `_run` catches only `TimeoutExpired` and
    `_scan_module` only `LmodQueryError`, so it would escape `scan_module_root`
    and cost the whole root rather than one module.

    See `conftest.c_locale_python` for why this has to be a subprocess.
    """

    @pytest.fixture
    def fake_lmod(self, tmp_path: Path) -> Path:
        """A stand-in for the lmod binary that emits bytes lmod could emit.

        `\\303\\251` and `\\303\\274` are UTF-8 `é` and `ü`; `\\377` is a lone
        `0xff`, which is not valid UTF-8 in any position. The first two prove
        the codec is UTF-8 rather than the locale's, the third proves
        `errors='replace'` — a modulefile may hold bytes in no encoding at
        all, and one of those must not be fatal either.
        """
        script = tmp_path / 'lmod'
        script.write_text(
            '#!/bin/sh\n'
            'printf \'whatis("Description: caf\\303\\251 by M\\303\\274ller \\377")\\n\' >&2\n'
        )
        script.chmod(0o755)
        return script

    def test_should_decode_as_utf8_when_the_locale_is_ascii(
        self, fake_lmod: Path, c_locale_python: Callable[[str], str]
    ) -> None:
        output = c_locale_python(
            'import os\n'
            'from pathlib import Path\n'
            'from ilifu_collector.lmod import RealLmodRuntime\n'
            f'os.environ["LMOD_CMD"] = {str(fake_lmod)!r}\n'
            f'os.environ["LMOD_DIR"] = {str(fake_lmod.parent)!r}\n'
            f'print(RealLmodRuntime().show(Path({str(fake_lmod.parent)!r}), "demo/1.0"))\n'
        )

        assert 'café' in output
        assert 'Müller' in output

    def test_should_read_a_utf8_man_page_when_the_locale_is_ascii(
        self, tmp_path: Path, c_locale_python: Callable[[str], str]
    ) -> None:
        """The same fault in `modules.py`, where it is worse than an abort.

        A man page decoded through the ASCII codec is stored *successfully*
        with every non-ASCII byte replaced. Ingest never re-reads the file, so
        the mojibake is permanent until someone notices and forces a rescan —
        a corrupted page rather than a loud failure.
        """
        man_dir = tmp_path / 'share' / 'man' / 'man1'
        man_dir.mkdir(parents=True)
        (man_dir / 'demo.1').write_bytes('.TH DEMO 1\n.SH NAME\ndemo \\- café by Müller\n'.encode())

        output = c_locale_python(
            'from pathlib import Path\n'
            'from ilifu_collector.lmod import FakeLmodRuntime, ModuleRecord\n'
            'from ilifu_collector.modules import scan_module_root\n'
            f'root = Path({str(tmp_path / "modules")!r})\n'
            'root.mkdir(exist_ok=True)\n'
            'record = ModuleRecord(\n'
            '    name="demo", version="1.0", full_name="demo/1.0",\n'
            '    modulefile=str(root / "demo" / "1.0.lua"),\n'
            ')\n'
            'runtime = FakeLmodRuntime(\n'
            '    records={str(root): [record]},\n'
            '    shown={"demo/1.0": '
            f'\'prepend_path("MANPATH","{man_dir.parent}")\'}},\n'
            ')\n'
            'packages = scan_module_root(root, runtime)\n'
            'print(packages[0].versions[0].manpages[0].roff)\n'
        )

        assert 'café by Müller' in output


class TestFakeLmodRuntime:
    def test_should_raise_the_same_error_as_the_real_one_when_a_module_is_unknown(self) -> None:
        # The double's failure shape has to match, or `modules.py`'s
        # error-handling paths are only ever exercised against a shape the
        # real runtime never produces.
        runtime = FakeLmodRuntime(records={}, shown={})

        with pytest.raises(LmodQueryError):
            runtime.show(ROOT, 'R/4.4.1')


class TestVersionlessModules:
    """A module whose `fullName` carries no version at all.

    `rpartition('/')` on a name with no slash puts the whole name in the
    *version* half, so `foo` would be catalogued as `foo/foo` — a version
    number that is the software's own name. spider reports `Version`
    separately, which is the only thing that actually knows.
    """

    @pytest.fixture(autouse=True)
    def _lmod_on_path(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Without this the test asserts one thing on a machine that has lmod
        # and another in a CI container: `list_modules` calls `find_lmod()`
        # before it ever reaches the parsing under test.
        monkeypatch.setenv('LMOD_CMD', '/opt/lmod/libexec/lmod')
        monkeypatch.setenv('LMOD_DIR', '/opt/lmod/libexec')

    def test_should_take_the_version_spider_reports_when_the_name_has_none(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        spider = {
            'standalone': {
                '/software/modules/common/standalone.lua': {
                    'fullName': 'standalone',
                    'Version': '2.1',
                    'mpath': str(ROOT),
                    'hidden': False,
                }
            }
        }
        monkeypatch.setattr(
            subprocess, 'run', Mock(return_value=_completed(stdout=json.dumps(spider)))
        )

        records = RealLmodRuntime().list_modules(ROOT)

        assert [(record.name, record.version) for record in records] == [('standalone', '2.1')]

    def test_should_fall_back_to_the_name_when_spider_reports_no_version_either(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        spider = {
            'standalone': {
                '/software/modules/common/standalone.lua': {
                    'fullName': 'standalone',
                    'mpath': str(ROOT),
                    'hidden': False,
                }
            }
        }
        monkeypatch.setattr(
            subprocess, 'run', Mock(return_value=_completed(stdout=json.dumps(spider)))
        )

        records = RealLmodRuntime().list_modules(ROOT)

        assert [(record.name, record.version) for record in records] == [
            ('standalone', 'standalone')
        ]
