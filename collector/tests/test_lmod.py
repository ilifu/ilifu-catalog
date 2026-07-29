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


class TestFakeLmodRuntime:
    def test_should_raise_the_same_error_as_the_real_one_when_a_module_is_unknown(self) -> None:
        # The double's failure shape has to match, or `modules.py`'s
        # error-handling paths are only ever exercised against a shape the
        # real runtime never produces.
        runtime = FakeLmodRuntime(records={}, shown={})

        with pytest.raises(LmodQueryError):
            runtime.show(ROOT, 'R/4.4.1')
