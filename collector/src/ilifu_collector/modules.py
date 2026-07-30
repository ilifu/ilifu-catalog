"""Scan an lmod module root into snapshot payloads.

lmod enumerates the root and renders each modulefile (`lmod.py`); this module
reads the result and walks the filesystem it points at. The split matters:
everything below is about `PATH` entries, executable bits and man page files,
and none of it knows what lua is.

## Why lmod does the reading

This module used to parse modulefiles as text, and could not. lmod's language
is a real language and real modulefiles use it — locals, `pathJoin`,
`os.getenv`, conditionals — so a text parser is an incomplete interpreter that
fails silently, dropping a version's whole inventory rather than erroring.
`lmod.py`'s docstring has the measurements. What arrives here instead is the
modulefile *after* lmod evaluated it:

    prepend_path("PATH","/software/common/R/4.4.1/bin")
    prepend_path("MANPATH","/software/common/R/4.4.1/share/man")
    whatis("Description: R 4.4.1")

Absolute paths, no locals, uniform quoting — two regexes over string literals.

## What is read out of it

Every path variable, not just `PATH` and `MANPATH`: `LD_LIBRARY_PATH`,
`LIBRARY_PATH`, `INCLUDE` and `PKG_CONFIG_PATH` all appear on the real cluster,
the environment panel already expects to show them, and now that lmod resolves
them there is no cost to keeping them. `setenv` gives the single-valued rest.

Both insertion ends and both single-value directives count — `append_path` as
well as `prepend_path`, `pushenv` as well as `setenv`. Recognising only half
of each pair is the same silent-loss bug as the old lua parser, just one
directive narrower: the version records nothing and the scan reports success.

`help([[ ... ]])` blocks are skipped wholesale rather than parsed line by line.
They contain arbitrary prose — one real modulefile's help text explains how to
run `pip install` — and a directive-shaped line inside documentation is not a
directive.
"""

from __future__ import annotations

import gzip
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Final

from ilifu_collector.libraries import scan_libraries
from ilifu_collector.lmod import LmodQueryError, LmodRuntime, ModuleRecord
from ilifu_collector.manpage_naming import parse_manpage_filename
from ilifu_collector.walking import is_executable_file, is_readable_file, sorted_children
from ilifu_contracts.snapshot import BinaryPayload, ManPagePayload, PackagePayload, VersionPayload

logger = logging.getLogger(__name__)

#: `prepend_path` and `append_path` are the same directive with opposite
#: insertion ends, and both are ordinary — appending `MANPATH` especially so.
#: Matching only the prepend form would reintroduce, one directive narrower,
#: exactly the fault that motivated moving to `module show`: a version records
#: no binaries and no man pages, and nothing says so.
#:
#: The optional third argument is lmod's delimiter override, written whenever
#: a variable is not colon-separated.
_PATH_DIRECTIVE_RE = re.compile(
    r'^(?:pre|ap)pend_path\s*\(\s*"(?P<variable>[^"]+)"\s*,\s*"(?P<value>[^"]*)"'
    r'(?:\s*,\s*"[^"]*")?\s*\)$'
)
#: `pushenv` is `setenv` that saves the previous value for `module unload` to
#: restore. The distinction has no meaning for a scan — both state what the
#: loaded environment holds — but a parser that knows only `setenv` drops the
#: variable entirely.
_SETENV_RE = re.compile(
    r'^(?:setenv|pushenv)\s*\(\s*"(?P<name>[^"]+)"\s*,\s*"(?P<value>[^"]*)"\s*\)$'
)
_HELP_BLOCK_OPEN = 'help(['
_HELP_BLOCK_CLOSE = ']])'

#: Directory names that sit *inside* an install prefix rather than being it.
_BIN_DIR_NAMES: Final = frozenset({'bin', 'sbin'})

#: Prefixes that are the machine, not an install. A modulefile putting
#: `/usr/local/bin` on `PATH` derives `/usr/local`, under which sits the
#: host's own Python and R — so a library scan there reports hundreds of the
#: system's libraries as that module's, and reports the same set again for
#: every other module that touches a system directory.
#:
#: An exact set rather than a prefix test on purpose: `/usr/local/software/R/
#: 4.4.1` is a perfectly ordinary install prefix that happens to live under
#: `/usr`, and excluding it would lose a real inventory.
_SYSTEM_PREFIXES: Final = frozenset({'/', '/usr', '/usr/local', '/opt', '/usr/share'})

PATH_VARIABLE: Final = 'PATH'
MANPATH_VARIABLE: Final = 'MANPATH'


class ModuleRootNotFoundError(Exception):
    """Raised when a configured module root does not exist on disk."""


@dataclass(frozen=True)
class _ParsedModulefile:
    path_lists: dict[str, list[str]] = field(default_factory=dict)
    single_values: dict[str, str] = field(default_factory=dict)


def scan_module_root(root: Path, lmod: LmodRuntime) -> list[PackagePayload]:
    """Scan every module lmod finds under `root` into packages.

    The package blurb is the first description any of its versions declares.
    Descriptions are per *version* (`whatis("Description: R 4.4.1")`) while a
    blurb belongs to the package, so some version's has to be picked; taking
    the first over lmod's sorted order at least makes the choice stable across
    scans, which is what stops it writing a change event on every rescan.
    """
    if not root.is_dir():
        raise ModuleRootNotFoundError(f'module root does not exist: {root}')

    # Failures are isolated at three levels, all of them logged: a modulefile
    # lmod cannot render (`_scan_module`), a directory that cannot be listed
    # and a file that cannot be read (`walking.py`). What none of them do yet
    # is *count* — the admin screen has nowhere to show "47 directories were
    # unreadable", so a permissions problem still narrows the catalogue more
    # quietly than it should. That surfacing is its own piece of work.
    versions_by_package: dict[str, list[VersionPayload]] = {}
    blurb_by_package: dict[str, str] = {}
    for record in lmod.list_modules(root):
        version = _scan_module(root, record, lmod)
        if version is None:
            continue
        versions_by_package.setdefault(record.name, []).append(version)
        if record.description and record.name not in blurb_by_package:
            blurb_by_package[record.name] = record.description

    return [
        PackagePayload(name=name, blurb=blurb_by_package.get(name), versions=versions)
        for name, versions in sorted(versions_by_package.items())
    ]


def _scan_module(root: Path, record: ModuleRecord, lmod: LmodRuntime) -> VersionPayload | None:
    """One module's payload, or None if lmod could not render its modulefile.

    A module that fails to render is skipped with a warning rather than
    aborting the root: `module show` fails for reasons specific to one
    modulefile (a lua error, a `load()` of something absent), and losing a
    whole root's catalogue to one broken file is the worse outcome.
    """
    try:
        shown = lmod.show(root, record.full_name)
    except LmodQueryError as error:
        logger.warning('could not read modulefile %s: %s', record.full_name, error)
        return None

    parsed = _parse_shown_modulefile(shown)
    path_dirs = parsed.path_lists.get(PATH_VARIABLE, [])
    manpath_dirs = parsed.path_lists.get(MANPATH_VARIABLE, [])

    env: dict[str, list[str]] = dict(parsed.path_lists)
    env.update({name: [value] for name, value in parsed.single_values.items()})
    prefix = _derive_prefix(path_dirs, record)

    return VersionPayload(
        version=record.version,
        prefix=prefix,
        modulefile=record.modulefile,
        env=env,
        libraries=[] if prefix in _SYSTEM_PREFIXES else scan_libraries(Path(prefix)),
        binaries=[
            binary for directory in path_dirs for binary in _find_executables(Path(directory))
        ],
        manpages=[page for directory in manpath_dirs for page in _read_manpages(Path(directory))],
    )


def _parse_shown_modulefile(shown: str) -> _ParsedModulefile:
    path_lists: dict[str, list[str]] = {}
    single_values: dict[str, str] = {}
    in_help_block = False

    for raw_line in shown.splitlines():
        line = raw_line.strip()

        if in_help_block:
            in_help_block = _HELP_BLOCK_CLOSE not in line
            continue
        if line.startswith(_HELP_BLOCK_OPEN):
            in_help_block = _HELP_BLOCK_CLOSE not in line
            continue

        path_match = _PATH_DIRECTIVE_RE.match(line)
        if path_match:
            # Modulefile order, not resolved PATH precedence: a prepend and an
            # append to the same variable end up either side of the inherited
            # value, which this scan does not model and does not need to. The
            # directories are walked as a set, and the environment panel shows
            # what the modulefile says in the order it says it — which is what
            # someone comparing the panel against `module show` expects.
            path_lists.setdefault(path_match['variable'], []).append(path_match['value'])
            continue

        setenv_match = _SETENV_RE.match(line)
        if setenv_match:
            single_values[setenv_match['name']] = setenv_match['value']

    return _ParsedModulefile(path_lists=path_lists, single_values=single_values)


def _derive_prefix(path_dirs: list[str], record: ModuleRecord) -> str:
    """The install prefix, taken from where the modulefile puts executables.

    There is nothing else to take it from. A modulefile is free to name its
    locals anything — `r_dir`, `python_dir`, `jdk_dir`; `root` appears in none
    of the 187 on the real cluster — and lmod's rendered output has resolved
    them away entirely, so there is no local left to inspect. What every
    modulefile does state truthfully is where its executables live, and that
    is `<prefix>/bin` by near-universal convention.

    A `PATH` entry that is not a bin directory is treated as the prefix
    itself: real installs (`git-lfs`, `gocryptfs`) drop executables at the top
    of their prefix, and a *container wrapper* modulefile points `PATH` at a
    directory of shell scripts — which is correctly not an install prefix, and
    simply has nothing under it for a library scan to find.
    """
    for directory in path_dirs:
        candidate = PurePosixPath(directory)
        if candidate.name in _BIN_DIR_NAMES:
            return str(candidate.parent)
    if path_dirs:
        return path_dirs[0]
    return str(Path(record.modulefile).parent)


def _find_executables(directory: Path) -> list[BinaryPayload]:
    return [
        BinaryPayload(name=entry.name, path=str(entry))
        for entry in sorted_children(directory)
        if is_executable_file(entry)
    ]


def _read_manpages(directory: Path) -> list[ManPagePayload]:
    manpages = []
    for section_dir in sorted_children(directory, 'man*'):
        for man_file in sorted_children(section_dir):
            if not is_readable_file(man_file):
                continue
            parsed_name = parse_manpage_filename(man_file.name)
            if parsed_name is None:
                logger.warning('unparseable man page filename: %s', man_file)
                continue
            name, section = parsed_name
            roff = _read_manpage_text(man_file)
            if roff is None:
                continue
            manpages.append(ManPagePayload(name=name, section=section, roff=roff))
    return manpages


def _read_manpage_text(man_file: Path) -> str | None:
    """A man page's roff, decoded as UTF-8 whatever the machine's locale is.

    `None` when the file cannot be read at all, so one unreadable page costs
    that page rather than the root — see `walking.py`.

    `errors='replace'` without `encoding=` is the worse half of this bug
    rather than the fix for it: text mode defaults to `locale.getencoding()`,
    so under `LANG=C` every non-ASCII byte is *successfully* replaced with
    U+FFFD and the page is stored looking fine. Ingest never re-reads the
    file, so that mojibake outlives the scan that caused it — unlike a raised
    error, which at least stops and says so.
    """
    try:
        if man_file.suffix == '.gz':
            with gzip.open(man_file, 'rt', encoding='utf-8', errors='replace') as gz_file:
                return gz_file.read()
        return man_file.read_text(encoding='utf-8', errors='replace')
    except OSError as error:
        logger.warning('could not read man page %s: %s', man_file, error)
        return None
