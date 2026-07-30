"""Shared fixtures for the collector tests.

`c_locale_python` exists because one class of bug in this package cannot be
reproduced in-process. Python resolves its default text encoding once, when
the interpreter starts, so no fixture, `monkeypatch.setenv` or `os.environ`
write inside a running test can make `open()` or `subprocess.run(text=True)`
behave the way they do on a node with `LANG=C`. Only a fresh interpreter can,
which is why these tests shell out to one.

The collector runs on a cluster login node, and `ANSIBLE_DEPLOY.md` documents
`watch` running under systemd — an environment that famously does *not*
inherit a login shell's `LANG`. So the ASCII default is the realistic case
for the daemon, not an exotic one.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Callable

import pytest

#: Everything needed to stop CPython quietly rescuing us from `LC_ALL=C`.
#: `PYTHONCOERCECLOCALE=0` disables PEP 538 locale coercion, which would
#: otherwise upgrade `C` to `C.UTF-8` where that locale exists and make the
#: test vacuous; `PYTHONUTF8=0` disables PEP 540 UTF-8 mode for the same
#: reason. Without both, this fixture proves nothing on most modern systems.
_ASCII_LOCALE_ENV = {
    'LC_ALL': 'C',
    'LANG': 'C',
    'PYTHONCOERCECLOCALE': '0',
    'PYTHONUTF8': '0',
}


#: The snippet's *own* stdout is ASCII under this locale too, so a bare
#: `print()` of anything non-ASCII raises `UnicodeEncodeError` before the
#: assertion is reached — failing every test here for a reason that has
#: nothing to do with what they test. Reconfiguring stdout separates the
#: subject (how the collector reads files and subprocesses) from the plumbing
#: (how the test reports what it read).
_UTF8_STDOUT_PREAMBLE = 'import sys\nsys.stdout.reconfigure(encoding="utf-8")\n'


@pytest.fixture
def c_locale_python() -> Callable[[str], str]:
    """Run a snippet in a fresh interpreter whose default encoding is ASCII.

    Returns the snippet's stdout, decoded as UTF-8. A snippet that raises
    fails the test with its traceback attached, which is what makes these
    tests readable when they go red: the failure is the `UnicodeDecodeError`
    itself.
    """

    def run(snippet: str) -> str:
        environment = dict(os.environ)
        environment.pop('PYTHONIOENCODING', None)
        environment.update(_ASCII_LOCALE_ENV)

        completed = subprocess.run(
            [sys.executable, '-c', _UTF8_STDOUT_PREAMBLE + snippet],
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            env=environment,
            timeout=60,
            check=False,
        )
        assert completed.returncode == 0, (
            f'snippet failed under an ASCII locale:\n{completed.stderr}'
        )
        return completed.stdout

    return run
