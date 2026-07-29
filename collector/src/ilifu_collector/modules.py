"""Scan an lmod module root into snapshot payloads.

Layout convention: `<root>/<name>/<version>.lua` — one modulefile per
installed version. Each modulefile is parsed *textually* (there is no lua
interpreter here, deliberately: the collector never executes cluster-provided
code) for the handful of constructs real modulefiles actually use:

- `local <var> = "<literal>"` and `local <var> = pathJoin(<args>)` — lua
  locals that later `prepend_path`/`setenv` calls typically reference rather
  than repeating a literal path.
- `prepend_path("PATH"|"MANPATH", <expr>)` — the multi-valued env vars this
  collector cares about; `<expr>` may be a string literal, a `pathJoin(...)`
  call, or a bare reference to an already-seen local.
- `setenv("<NAME>", <expr>)` — any other single-valued env var, most commonly
  `<NAME>_HOME`.

Anything shaped differently (a modulefile computing a path from
`os.getenv(...)`, string concatenation, an empty `pathJoin()`) is logged via
`logger.warning` and skipped rather than silently dropped or crashing the
whole scan — one modulefile with an unusual line should not take down a
~1400-package scan.
"""

from __future__ import annotations

import gzip
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path

from ilifu_collector.manpage_naming import parse_manpage_filename
from ilifu_contracts.snapshot import BinaryPayload, ManPagePayload, PackagePayload, VersionPayload

logger = logging.getLogger(__name__)

_LOCAL_STRING_RE = re.compile(r'^local\s+(?P<var>\w+)\s*=\s*"(?P<value>[^"]*)"$')
_LOCAL_PATHJOIN_RE = re.compile(r'^local\s+(?P<var>\w+)\s*=\s*pathJoin\((?P<args>.*)\)$')
_PREPEND_PATH_RE = re.compile(
    r'^prepend_path\(\s*"(?P<variable>PATH|MANPATH)"\s*,\s*(?P<expr>.+?)\s*\)$'
)
_SETENV_RE = re.compile(r'^setenv\(\s*"(?P<name>[^"]+)"\s*,\s*(?P<expr>.+?)\s*\)$')
_QUOTED_LITERAL_RE = re.compile(r'^"(?P<value>[^"]*)"$')
_PATHJOIN_CALL_RE = re.compile(r'^pathJoin\((?P<args>.*)\)$')
_BARE_IDENTIFIER_RE = re.compile(r'^\w+$')


class ModuleRootNotFoundError(Exception):
    """Raised when a configured module root does not exist on disk."""


@dataclass(frozen=True)
class _ParsedModulefile:
    prefix: str
    path_dirs: list[str] = field(default_factory=list)
    manpath_dirs: list[str] = field(default_factory=list)
    other_env: dict[str, list[str]] = field(default_factory=dict)


def scan_module_root(root: Path) -> list[PackagePayload]:
    """Scan every `<root>/<name>/<version>.lua` modulefile into packages."""
    if not root.is_dir():
        raise ModuleRootNotFoundError(f'module root does not exist: {root}')

    # TODO: survive an unreadable directory. Parse failures are already isolated
    # per modulefile, but PermissionError and OSError from the directory walk and
    # from reading man pages still propagate out of here, so one EACCES directory
    # on shared cluster storage takes down a whole ~1400-package scan. Needs to
    # record the unreadable path and continue, and surface the count to the admin
    # screen so a permissions problem is visible rather than silently narrowing
    # the catalogue.

    packages = []
    for package_dir in sorted(entry for entry in root.iterdir() if entry.is_dir()):
        versions = [
            _scan_modulefile(modulefile) for modulefile in sorted(package_dir.glob('*.lua'))
        ]
        if versions:
            packages.append(PackagePayload(name=package_dir.name, versions=versions))
    return packages


def _scan_modulefile(modulefile: Path) -> VersionPayload:
    parsed = _parse_modulefile_text(modulefile.read_text(errors='replace'), modulefile)

    env: dict[str, list[str]] = {}
    if parsed.path_dirs:
        env['PATH'] = parsed.path_dirs
    if parsed.manpath_dirs:
        env['MANPATH'] = parsed.manpath_dirs
    env.update(parsed.other_env)

    binaries = [
        binary for directory in parsed.path_dirs for binary in _find_executables(Path(directory))
    ]
    manpages = [
        manpage for directory in parsed.manpath_dirs for manpage in _read_manpages(Path(directory))
    ]

    return VersionPayload(
        version=modulefile.stem,
        prefix=parsed.prefix,
        modulefile=str(modulefile),
        env=env,
        binaries=binaries,
        manpages=manpages,
    )


def _parse_modulefile_text(text: str, modulefile: Path) -> _ParsedModulefile:
    local_vars: dict[str, str] = {}
    path_dirs: list[str] = []
    manpath_dirs: list[str] = []
    other_env: dict[str, list[str]] = {}

    for raw_line in text.splitlines():
        line = raw_line.strip()

        local_string_match = _LOCAL_STRING_RE.match(line)
        if local_string_match:
            local_vars[local_string_match['var']] = local_string_match['value']
            continue

        local_pathjoin_match = _LOCAL_PATHJOIN_RE.match(line)
        if local_pathjoin_match:
            resolved = _resolve_pathjoin_args(local_pathjoin_match['args'], local_vars)
            if resolved is None:
                logger.warning('unparsed modulefile expression in %s: %s', modulefile, line)
            else:
                local_vars[local_pathjoin_match['var']] = resolved
            continue

        prepend_path_match = _PREPEND_PATH_RE.match(line)
        if prepend_path_match:
            resolved = _resolve_lua_expression(prepend_path_match['expr'], local_vars)
            if resolved is None:
                logger.warning('unparsed modulefile expression in %s: %s', modulefile, line)
            elif prepend_path_match['variable'] == 'PATH':
                path_dirs.append(resolved)
            else:
                manpath_dirs.append(resolved)
            continue

        setenv_match = _SETENV_RE.match(line)
        if setenv_match:
            resolved = _resolve_lua_expression(setenv_match['expr'], local_vars)
            if resolved is None:
                logger.warning('unparsed modulefile expression in %s: %s', modulefile, line)
            else:
                other_env[setenv_match['name']] = [resolved]
            continue

    prefix = local_vars.get('root', str(modulefile.parent))
    return _ParsedModulefile(
        prefix=prefix, path_dirs=path_dirs, manpath_dirs=manpath_dirs, other_env=other_env
    )


def _resolve_lua_expression(expr: str, local_vars: dict[str, str]) -> str | None:
    """Resolve a lua-source-level expression: a literal, `pathJoin(...)`, or a local ref."""
    quoted_literal_match = _QUOTED_LITERAL_RE.match(expr)
    if quoted_literal_match:
        return quoted_literal_match['value']

    pathjoin_call_match = _PATHJOIN_CALL_RE.match(expr)
    if pathjoin_call_match:
        return _resolve_pathjoin_args(pathjoin_call_match['args'], local_vars)

    if _BARE_IDENTIFIER_RE.match(expr):
        return local_vars.get(expr)

    return None


def _resolve_pathjoin_args(args_text: str, local_vars: dict[str, str]) -> str | None:
    """Resolve `pathJoin(a, b, ...)` arguments, joining flat (non-nested) segments."""
    # NOTE: `''.split(',')` yields `['']`, never `[]`, so `resolved_parts` is
    # never empty here — an unparseable (e.g. blank) first argument already
    # returns `None` above, which is what makes `pathJoin()` with no
    # arguments resolve to "unparsed" rather than reaching this line.
    resolved_parts = []
    for raw_arg in args_text.split(','):
        resolved_arg = _resolve_lua_expression(raw_arg.strip(), local_vars)
        if resolved_arg is None:
            return None
        resolved_parts.append(resolved_arg)

    joined = resolved_parts[0].rstrip('/')
    for part in resolved_parts[1:]:
        joined = f'{joined}/{part.strip("/")}'
    return joined


def _find_executables(directory: Path) -> list[BinaryPayload]:
    if not directory.is_dir():
        return []

    return [
        BinaryPayload(name=entry.name, path=str(entry))
        for entry in sorted(directory.iterdir())
        if entry.is_file() and entry.stat().st_mode & 0o111
    ]


def _read_manpages(directory: Path) -> list[ManPagePayload]:
    if not directory.is_dir():
        return []

    manpages = []
    section_dirs = sorted(
        entry for entry in directory.iterdir() if entry.is_dir() and entry.name.startswith('man')
    )
    for section_dir in section_dirs:
        for man_file in sorted(entry for entry in section_dir.iterdir() if entry.is_file()):
            parsed_name = parse_manpage_filename(man_file.name)
            if parsed_name is None:
                logger.warning('unparseable man page filename: %s', man_file)
                continue
            name, section = parsed_name
            manpages.append(
                ManPagePayload(name=name, section=section, roff=_read_manpage_text(man_file))
            )
    return manpages


def _read_manpage_text(man_file: Path) -> str:
    if man_file.suffix == '.gz':
        with gzip.open(man_file, 'rt', errors='replace') as gz_file:
            return gz_file.read()
    return man_file.read_text(errors='replace')
