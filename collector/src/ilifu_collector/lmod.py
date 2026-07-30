"""Every lmod invocation the collector makes, behind one narrow seam.

`modules.py` needs two things from lmod: what modules a root contains, and
what each one does to the environment. Both come from subprocesses, and
`LmodRuntime` is the seam that keeps that fact out of `modules.py` — which is
written entirely against the protocol, so its tests run in plain CI containers
where lmod is not installed, exactly as `containers.py` is tested without
apptainer.

## Why lmod rather than parsing the lua

The collector used to read modulefiles as text. It cannot: lmod's language is
a real language, and real modulefiles use it. Locals, `pathJoin`, `os.getenv`,
conditionals and single-quoted strings all appear on the ilifu cluster, and a
regex that missed just the quote style found no binaries and no man pages for
173 of 187 modulefiles. Re-implementing lmod's evaluator to fix that is a
losing race against whatever the next modulefile does.

`module show` is that evaluator, already installed on every node that has the
modules. It emits the modulefile fully resolved — locals substituted,
`pathJoin` expanded, paths absolute, quoting uniform — which reduces the
parser in `modules.py` to two regexes over literal strings.

The cost is that the collector now runs lmod, which evaluates cluster-provided
lua in lmod's own sandbox. That is a real change from "never executes
cluster-provided code", and it is the same thing every user does with `module
load`. Measured on the real cluster: ~0.04s per modulefile, ~9s for all 187.

## The two commands, and their quirks

`spider -o spider-json <root>` enumerates. One invocation covers a whole root
in ~0.05s and reports `fullName`, `Version`, `mpath` and the description — but
**not** `MANPATH`, which is why it cannot replace `show`.

`module show <name>/<version>` renders one modulefile. Two traps:

- **It writes the modulefile to stderr.** stdout carries shell `export`
  statements meant for `eval`, including a base64 module table. Reading the
  wrong stream gets you no directives at all.
- **It will not accept a file path**, only a `name/version` resolved through
  `MODULEPATH`. So `MODULEPATH` is set to exactly the root being scanned:
  that makes resolution unambiguous when two roots hold the same name, and it
  is what stops a snapshot for one root quietly containing another's modules.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Protocol

logger = logging.getLogger(__name__)

#: Generous, because it bounds a whole root: `spider` reads every modulefile
#: under it, off shared cluster storage that may be cold.
SPIDER_TIMEOUT_SECONDS: Final = 300

#: One modulefile. Measured at ~0.04s on the real cluster, so 60s is three
#: orders of magnitude of headroom — but it is a bound, and `ApptainerRuntime`
#: not having one is a standing bug that hangs `watch` forever.
SHOW_TIMEOUT_SECONDS: Final = 60


class LmodNotAvailableError(Exception):
    """Raised when lmod cannot be located on the machine running the collector."""


class LmodQueryError(Exception):
    """Raised when an lmod invocation fails, times out, or returns nonsense."""


@dataclass(frozen=True)
class ModuleRecord:
    """One installed modulefile, as lmod's own index reports it."""

    name: str
    version: str
    full_name: str
    modulefile: str
    description: str | None = None


@dataclass(frozen=True)
class LmodLocation:
    """Where the two lmod entry points live on this machine."""

    lmod_cmd: str
    spider_cmd: str


class LmodRuntime(Protocol):
    """Anything that can enumerate a module root and render one modulefile."""

    def list_modules(self, root: Path) -> list[ModuleRecord]:
        """Every non-hidden module lmod finds under `root`, sorted by name then version."""
        ...

    def show(self, root: Path, full_name: str) -> str:
        """Render `full_name`'s modulefile as lmod evaluates it."""
        ...


def find_lmod() -> LmodLocation:
    """Locate lmod, preferring the variables its own shell init exports.

    `module` is a shell function, never a binary on `PATH`, so there is
    nothing to `which` by that name. What lmod's init does export is
    `LMOD_CMD` (the binary the function calls) and `LMOD_DIR` (the directory
    holding it and `spider`) — and a login shell that sourced that init passes
    both to a subprocess, which is the normal case on a cluster node.

    The `PATH` fallback covers the case where it did not: some installations
    put `lmod` itself on `PATH` without exporting anything.
    """
    lmod_cmd = os.environ.get('LMOD_CMD') or shutil.which('lmod')
    if not lmod_cmd:
        raise LmodNotAvailableError(
            'lmod was not found: neither LMOD_CMD is set nor is `lmod` on PATH. '
            'The module scanner reads modulefiles through `module show`, so it must run '
            'on a machine where lmod is installed — a cluster login node, not the server.'
        )

    lmod_dir = os.environ.get('LMOD_DIR') or str(Path(lmod_cmd).parent)
    return LmodLocation(lmod_cmd=lmod_cmd, spider_cmd=str(Path(lmod_dir) / 'spider'))


class RealLmodRuntime:
    """`LmodRuntime` backed by the `lmod` and `spider` binaries via subprocess."""

    def list_modules(self, root: Path) -> list[ModuleRecord]:
        location = find_lmod()
        completed = _run(
            [location.spider_cmd, '-o', 'spider-json', str(root)],
            timeout=SPIDER_TIMEOUT_SECONDS,
            description=f'spider {root}',
        )
        return _parse_spider_json(completed.stdout, root)

    def show(self, root: Path, full_name: str) -> str:
        location = find_lmod()
        # MODULEPATH replaces rather than extends the inherited one: see the
        # module docstring. `bash` is the shell dialect lmod writes its stdout
        # in, and is required even though that stream is discarded.
        environment = {**os.environ, 'MODULEPATH': str(root)}
        completed = _run(
            [location.lmod_cmd, 'bash', 'show', full_name],
            timeout=SHOW_TIMEOUT_SECONDS,
            description=f'module show {full_name}',
            env=environment,
        )
        return _strip_show_banner(completed.stderr)


class FakeLmodRuntime:
    """In-memory `LmodRuntime` double: no lmod installation required.

    Configured with the records a root contains and the `module show` output
    each `full_name` renders to, so `modules.py`'s tests exercise its real
    parsing and filesystem walking while never shelling out. An unconfigured
    name raises `LmodQueryError`, the same failure shape a real `module show`
    produces for a module that does not resolve — which is what makes
    `modules.py`'s error handling reachable without a broken lmod install.
    """

    def __init__(
        self,
        records: dict[str, list[ModuleRecord]],
        shown: dict[str, str],
    ) -> None:
        self._records = records
        self._shown = shown

    def list_modules(self, root: Path) -> list[ModuleRecord]:
        return self._records.get(str(root), [])

    def show(self, root: Path, full_name: str) -> str:
        try:
            return self._shown[full_name]
        except KeyError:
            raise LmodQueryError(
                f'no fake `module show` output configured for {full_name!r} under {root}'
            ) from None


def _run(
    command: list[str],
    *,
    timeout: int,
    description: str,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            # Both are load-bearing. `text=True` alone decodes with
            # `locale.getencoding()` and `errors='strict'`, so under `LANG=C`
            # — an ASCII locale, and the normal one for a systemd unit, which
            # is how `watch` is documented to run — one accented character
            # anywhere in a modulefile raises `UnicodeDecodeError` from inside
            # `subprocess.run`. That escapes both the catch below and
            # `_scan_module`'s, costing the whole root instead of one module.
            encoding='utf-8',
            errors='replace',
            check=False,
            timeout=timeout,
            env=env,
        )
    except subprocess.TimeoutExpired as error:
        raise LmodQueryError(f'{description} timed out after {timeout}s') from error

    if completed.returncode != 0:
        raise LmodQueryError(
            f'{description} failed (exit {completed.returncode}): {completed.stderr.strip()}'
        )
    return completed


def _parse_spider_json(raw: str, root: Path) -> list[ModuleRecord]:
    try:
        index = json.loads(raw)
    except json.JSONDecodeError as error:
        raise LmodQueryError(f'could not parse spider output as JSON: {error}') from error

    entries = [entry for versions in index.values() for entry in versions.items()]
    records = [
        _record_from(modulefile, entry)
        for modulefile, entry in entries
        # `mpath` is what scopes the result to one root. spider reports
        # everything on MODULEPATH, and a snapshot describes a single root —
        # so a module borrowed from another root would be uploaded as this
        # one's, and the diff engine, which scopes removals per root, would
        # resurrect it on every scan.
        if entry.get('mpath') == str(root) and not entry.get('hidden', False)
    ]
    if entries and not records:
        _warn_every_module_was_filtered_out(entries, root)
    return sorted(records, key=lambda record: (record.name, record.version))


def _warn_every_module_was_filtered_out(
    entries: list[tuple[str, dict[str, object]]], root: Path
) -> None:
    """Say so when a non-empty index yields nothing, and say which strings differed.

    This is the one shape of empty result that is never a legitimate answer.
    A snapshot reporting no packages is applied as a *removal* of everything
    the root held, so an over-strict filter here reads downstream as "the
    administrator uninstalled the entire cluster" — and succeeds. The most
    plausible cause is a registered root that is a symlink, where lmod
    reports the resolved target and this exact-match comparison rejects
    every entry.

    Deliberately not an exception: spider legitimately reports other roots on
    `MODULEPATH`, so an index that is entirely another root's is possible
    without anything being wrong. The server refuses to apply the resulting
    wipe (`ingest.py`); this is what tells whoever reads the collector's log
    which two strings failed to match.
    """
    reported = sorted({str(entry.get('mpath')) for _, entry in entries})
    logger.warning(
        'spider reported %d module(s) under %s but none matched the scan root: '
        'every entry was filtered out by mpath. Expected mpath %r, saw %s. '
        'If the root is a symlink, register the path lmod reports.',
        len(entries),
        root,
        str(root),
        ', '.join(repr(mpath) for mpath in reported[:5]),
    )


def _record_from(modulefile: str, entry: dict[str, object]) -> ModuleRecord:
    full_name = str(entry['fullName'])
    # rsplit, not split: a name may contain slashes (lmod's hierarchical
    # layouts) but a version never does, so the last segment is the version
    # and everything before it is the name. Real cases this has to get right
    # include `rfmix/default` and `bwa/github`, where the version is a word.
    name, separator, version = full_name.rpartition('/')
    if not separator:
        # A module with no version at all: `fullName` is just the name, and
        # the partition above would make the name its own version, cataloguing
        # `foo` as `foo/foo`. spider reports `Version` separately, so prefer
        # what lmod says and fall back to the bare name.
        name = full_name
        version = str(entry.get('Version') or full_name)
    description = entry.get('Description')
    return ModuleRecord(
        name=name,
        version=version,
        full_name=full_name,
        modulefile=modulefile,
        description=str(description) if description is not None else None,
    )


def _strip_show_banner(shown: str) -> str:
    """Drop the rule/filename/rule header `module show` prints above the modulefile.

    Left in place it is harmless to the parser — none of the three lines
    matches a directive — but it would land in logs and error messages as
    though it were part of the modulefile.
    """
    lines = shown.splitlines(keepends=True)
    body_start = 0
    for index, line in enumerate(lines[:3]):
        if set(line.strip()) == {'-'} or line.strip().endswith(':'):
            body_start = index + 1
    return ''.join(lines[body_start:])
