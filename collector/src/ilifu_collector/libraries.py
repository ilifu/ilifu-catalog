"""Read the R libraries and Python distributions installed under a prefix.

A module version's prefix is not just a place binaries come from — for `R` and
`python` it is also where several hundred libraries live, and those are what
people actually search for. Nothing in the catalogue is *named* `ggplot2` or
`numpy`; they live inside `R/4.4.1` and `python/3.13.2`, and the answer to
someone typing one of them is `module load python/3.13.2`.

## Two sources, one parser

The filesystem walk below is module-only. The layout knowledge and the
metadata parser are shared with the container scanner (`containers.py`),
which reaches the same files *inside* an image: the `*_metadata_find_command`
builders render the layouts as in-image `find` commands, and
`library_from_metadata_text` parses what an in-image `cat` returned. Keeping
the builders here, beside the constants they render, keeps every layout
change in this one file — forgetting a second *file* would silently
under-report, which is the failure this module exists to prevent. It is
still two *forms* in this file, though: the walk and the find patterns each
encode the layouts, and they deliberately disagree about `dist-packages`
(see `_PYTHON_PACKAGES_DIR_NAMES`) — so a layout edit means touching the
walk functions and the constants both, and deciding for each side.

## Filesystem only

Nothing here runs `Rscript -e 'installed.packages()'` or `pip list`. An
installed library tree already carries its own inventory as text, one file per
library, so executing anything would buy nothing but a process per version —
of which there are 19 for python alone on the real cluster — plus the timeout
and hang handling that comes with it.

Two layouts, both stable for a decade or more, each in `lib` or `lib64`:

    <prefix>/lib{,64}/R/{site-library,library}/<name>/DESCRIPTION
    <prefix>/lib{,64}/python<X.Y>/site-packages/<dist>-<ver>.dist-info/METADATA
    <prefix>/lib{,64}/python<X.Y>/site-packages/<dist>.egg-info[/PKG-INFO]

They are the same format inside — RFC 822-ish headers — which is why one
parser reads all three.

The variants are not thoroughness for its own sake. `lib64` is where the RHEL
family installs on a 64-bit host, and `site-library` is where every CRAN
package lands on a managed R install — `library` alone is R's bundled ~30. A
prefix in either shape scans clean and reports almost nothing, which is the
one failure this package is built to make impossible.

## What "one library" means

The result is sorted by `(ecosystem, name)` and carries at most one entry per
pair, and both properties are load-bearing rather than tidy. The contract
rejects a duplicate outright, and the server's diff keys on exactly that pair;
a walk that returned its entries in `os.scandir` order, or returned the same
distribution twice from two interpreter trees, would write an "updated …
libraries" change event on every scan of an install nobody had touched.
"""

from __future__ import annotations

import logging
import shlex
from collections.abc import Iterable, Sequence
from pathlib import Path, PurePosixPath
from typing import Final, Literal

from pydantic import ValidationError

from ilifu_collector.walking import is_readable_file, sorted_children
from ilifu_contracts.snapshot import LibraryPayload

logger = logging.getLogger(__name__)

#: Mirrors `LibraryPayload.ecosystem`. Spelled as the literal type rather
#: than `str` so mypy checks the one call that has to agree with the
#: contract, which a `# type: ignore` on that line used to hide.
Ecosystem = Literal['r', 'python']

ECOSYSTEM_R: Final[Ecosystem] = 'r'
ECOSYSTEM_PYTHON: Final[Ecosystem] = 'python'

#: A PATH entry named one of these is `<prefix>/bin`-shaped, so its parent
#: is the install prefix. One constant because both scanners derive prefixes
#: with the same rule (`modules._derive_prefix`,
#: `containers._install_prefixes`) — as separate copies, editing one made
#: module and container roots derive different prefixes from the same PATH,
#: which surfaces as one side silently reporting no libraries.
PREFIX_BIN_DIR_NAMES: Final = frozenset({'bin', 'sbin'})

#: Both, because the RHEL family — the usual HPC base — installs 64-bit
#: Python and R under `lib64`. Where `lib` is a symlink to `lib64` the same
#: tree is simply walked twice, which the `(ecosystem, name)` dedup absorbs.
_LIB_DIR_NAMES: Final = ('lib', 'lib64')

#: In R's own precedence order. `.Library.site` precedes `.Library` on
#: `.libPaths()`, so when a package is in both trees it is site-library's copy
#: that `library(x)` loads — and first-seen-wins in `scan_libraries` turns
#: this tuple's order into that answer. `library` alone is R's bundled set of
#: about 30 packages; on a managed install every CRAN package is in
#: `site-library`, so omitting it reports almost nothing anyone searches for.
_R_LIBRARY_DIR_NAMES: Final = ('site-library', 'library')
_R_SUBDIR: Final = 'R'
_R_METADATA_FILE: Final = 'DESCRIPTION'


def r_library_rank(file_path: str) -> int:
    """Where `file_path`'s library tree sits in R's precedence order.

    Beside the tuple that defines that order, and derived from its index,
    because the container scanner has to re-rank what its `find` returns and
    a second copy of the order would be a copy that drifts: add a tree to
    `_R_LIBRARY_DIR_NAMES` and the find picks it up automatically, so a
    ranking that named one member as a literal would sort every hit from the
    new tree last and hand the dedup a bundled copy of a package that
    `library(x)` loads from elsewhere.

    A path under no known tree ranks after all of them rather than raising:
    the finds start inside these trees, so this is unreachable in practice,
    and guessing high is the harmless direction.
    """
    for rank, library_dir in enumerate(_R_LIBRARY_DIR_NAMES):
        if f'/{library_dir}/' in file_path:
            return rank
    return len(_R_LIBRARY_DIR_NAMES)


_PYTHON_INTERPRETER_GLOB: Final = 'python*'
_SITE_PACKAGES: Final = 'site-packages'
_DIST_INFO_SUFFIX: Final = '.dist-info'
_DIST_INFO_METADATA: Final = 'METADATA'
_EGG_INFO_SUFFIX: Final = '.egg-info'
_EGG_INFO_METADATA: Final = 'PKG-INFO'

_VERSION_FIELD: Final = 'version'

#: Which header names a library in each ecosystem's metadata format. Derived
#: from the ecosystem rather than passed alongside it: with two entry points
#: (file and text), a caller pairing the wrong field with an ecosystem would
#: silently lose every library of one kind.
_NAME_FIELD_BY_ECOSYSTEM: Final[dict[Ecosystem, str]] = {
    ECOSYSTEM_R: 'package',
    ECOSYSTEM_PYTHON: 'name',
}

#: Debian renames `site-packages` to `dist-packages`, and Debian-based images
#: are the common container base — read on the container side only. The
#: filesystem walk above stays `site-packages`-only for now: module prefixes
#: on the cluster are vanilla builds, and widening the module-side walk is a
#: separate decision, not a drive-by.
_PYTHON_PACKAGES_DIR_NAMES: Final = (_SITE_PACKAGES, 'dist-packages')

#: `{p}/lib/python3.13/site-packages/x.dist-info/METADATA` measured from
#: `{p}/lib`: four levels. Also reaches Debian's version-less
#: `python3/dist-packages` tree at the same depth.
_PYTHON_METADATA_MAX_DEPTH: Final = 4

_PYTHON_METADATA_PATTERNS: Final = tuple(
    f'*/{packages_dir}/{shape}'
    for packages_dir in _PYTHON_PACKAGES_DIR_NAMES
    for shape in (
        f'*{_DIST_INFO_SUFFIX}/{_DIST_INFO_METADATA}',
        f'*{_EGG_INFO_SUFFIX}/{_EGG_INFO_METADATA}',
        f'*{_EGG_INFO_SUFFIX}',
    )
)


def scan_libraries(prefix: Path) -> list[LibraryPayload]:
    """Every R library and Python distribution installed under `prefix`.

    Sorted by `(ecosystem, name)`, at most one entry per pair — see the module
    docstring for why both matter. A prefix with neither tree, or no prefix at
    all, yields an empty list rather than an error: a container-wrapper module
    derives a prefix that is a directory of shell scripts, which is a normal
    thing to find and not a failure.
    """
    found: dict[tuple[str, str], LibraryPayload] = {}
    for payload in (*_scan_r_libraries(prefix), *_scan_python_distributions(prefix)):
        # First seen wins, over a sorted walk, so a prefix carrying the same
        # distribution in two interpreter trees — real: `mamba` ships one
        # under `lib/python3.12` and again under `lib/python3.1` — resolves
        # the same way on every scan instead of by directory-listing luck.
        found.setdefault((payload.ecosystem, payload.name), payload)

    return sorted(found.values(), key=lambda library: (library.ecosystem, library.name))


def _scan_r_libraries(prefix: Path) -> list[LibraryPayload]:
    libraries = []
    for library_root in _r_library_roots(prefix):
        for library_dir in sorted_children(library_root):
            metadata_file = library_dir / _R_METADATA_FILE
            if not is_readable_file(metadata_file):
                continue
            library = _library_from(metadata_file, ECOSYSTEM_R)
            if library is not None:
                libraries.append(library)
    return libraries


def _r_library_roots(prefix: Path) -> list[Path]:
    """Every R library tree under `prefix`, most-preferred first.

    The order is what `scan_libraries`' first-seen-wins dedup consumes, so it
    has to be R's own rather than alphabetical — see `_R_LIBRARY_DIR_NAMES`.
    """
    return [
        prefix / lib_dir / _R_SUBDIR / library_dir
        for lib_dir in _LIB_DIR_NAMES
        for library_dir in _R_LIBRARY_DIR_NAMES
    ]


def _scan_python_distributions(prefix: Path) -> list[LibraryPayload]:
    libraries = []
    for lib_dir in _LIB_DIR_NAMES:
        for interpreter_dir in sorted_children(prefix / lib_dir, _PYTHON_INTERPRETER_GLOB):
            for entry in sorted_children(interpreter_dir / _SITE_PACKAGES):
                metadata_file = _python_metadata_file(entry)
                if metadata_file is None:
                    continue
                library = _library_from(metadata_file, ECOSYSTEM_PYTHON)
                if library is not None:
                    libraries.append(library)
    return libraries


def _python_metadata_file(entry: Path) -> Path | None:
    """The metadata file for a `site-packages` entry, if it describes an install.

    Most of `site-packages` is importable modules, which describe nothing.
    The `.egg-info` case is two shapes because both exist in the wild: a
    directory containing `PKG-INFO`, and a single flat file.
    """
    if entry.name.endswith(_DIST_INFO_SUFFIX):
        metadata = entry / _DIST_INFO_METADATA
        return metadata if is_readable_file(metadata) else None
    if entry.name.endswith(_EGG_INFO_SUFFIX):
        if entry.is_dir():
            metadata = entry / _EGG_INFO_METADATA
            return metadata if is_readable_file(metadata) else None
        return entry
    return None


def _library_from(metadata_file: Path, ecosystem: Ecosystem) -> LibraryPayload | None:
    fields = _read_metadata_headers(metadata_file)
    return _library_from_fields(fields, ecosystem, source=str(metadata_file))


def library_from_metadata_text(
    text: str, ecosystem: Ecosystem, source: str
) -> LibraryPayload | None:
    """One library from already-read metadata text, or None with a warning.

    The container scanner's entry point: its metadata arrives as `cat`
    output from inside an image, where there is no `Path` to stream from.
    `source` is whatever names the text's origin in the warning — for a
    container, the in-image path and the `.sif` it came from.
    """
    fields = _parse_metadata_headers(text.splitlines())
    return _library_from_fields(fields, ecosystem, source=source)


def _library_from_fields(
    fields: dict[str, str], ecosystem: Ecosystem, source: str
) -> LibraryPayload | None:
    name = fields.get(_NAME_FIELD_BY_ECOSYSTEM[ecosystem], '').strip()
    version = fields.get(_VERSION_FIELD, '').strip()
    if not name or not version:
        # Skipped rather than guessed at: an entry that cannot say what it is
        # or which version it is has no value in a catalogue whose entire
        # purpose is answering exactly that.
        logger.warning('incomplete library metadata in %s', source)
        return None
    try:
        return LibraryPayload(ecosystem=ecosystem, name=name, version=version)
    except ValidationError as error:
        # The contract bounds these fields precisely because they come from
        # files nobody in this project wrote; an over-long value is that
        # file's problem, and must cost that one library — unguarded, the
        # `ValidationError` escaped both scan paths and killed the whole
        # root's scan on one absurd metadata file.
        logger.warning('invalid library metadata in %s: %s', source, error)
        return None


def _read_metadata_headers(path: Path) -> dict[str, str]:
    """Parse the RFC 822-ish header block at the top of `path`.

    R's `DESCRIPTION` and PEP 566's `METADATA` are the same shape: `Field:
    value` lines, continuations indented, and — for `METADATA` — a free-text
    body after the first blank line. Three details are load-bearing:

    - **Stop at the blank line.** That body is usually the project's entire
      README, and a Python README very often contains a line reading
      `Version: 1.0.0` in an install snippet. Reading past the blank line
      lets prose overwrite the real field.
    - **First occurrence wins.** `METADATA` legitimately repeats fields
      (`Project-URL`, `Classifier`), so "last wins" is the wrong rule.
    - **Skip indented lines.** They continue the previous field. dplyr's
      `Authors@R:` continuation contains `person(..., role = c("aut"))`,
      which a line-splitter reads as a field named `person(...`.

    Streaming rather than `read_text()` is not a micro-optimisation: some
    `METADATA` files are megabytes of markdown, and a scan of a real root
    opens thousands of these off shared storage.
    """
    fields: dict[str, str] = {}
    try:
        # `encoding=` is not optional next to `errors=`: without it the codec
        # is the machine's locale, so under `LANG=C` a library whose name or
        # version carries a non-ASCII byte is stored mangled rather than
        # refused — and stably mangled, so no rescan ever corrects it.
        with path.open('rt', encoding='utf-8', errors='replace') as stream:
            _parse_metadata_headers(stream, into=fields)
    except OSError as error:
        # `fields` keeps whatever parsed before the failure: Name and Version
        # usually arrive in the first buffered read, and an EIO later in a
        # megabytes-long header block must not discard them — the library
        # vanishing from the snapshot is a *removal* on the server.
        logger.warning('could not read library metadata %s: %s', path, error)
    return fields


def _parse_metadata_headers(
    lines: Iterable[str], into: dict[str, str] | None = None
) -> dict[str, str]:
    """The three line rules from the docstring above, over any line source.

    An iterable of lines rather than a string, so `_read_metadata_headers`
    keeps streaming (MB-sized `METADATA` off shared storage) while
    `library_from_metadata_text` passes `str.splitlines()`. `into` lets the
    streaming caller keep the fields parsed before a mid-read `OSError`.
    """
    fields: dict[str, str] = {} if into is None else into
    for raw_line in lines:
        line = raw_line.rstrip('\n')
        if not line.strip():
            break
        if line[:1] in ' \t':
            continue
        field_name, separator, value = line.partition(':')
        if separator:
            fields.setdefault(field_name.strip().lower(), value.strip())
    return fields


#: Every in-image find, as a POSIX `sh` script: sift the start points down
#: to the ones that are there, then run find over those — and over nothing
#: at all when none of them are, which is a success with no output rather
#: than a command to forgive.
#:
#: Sifting first is what lets find's exit status mean something again. GNU
#: find exits 1 for *every* error, not only for a start point it could not
#: open, so the `|| [ $? -eq 1 ]` this replaced forgave an unreadable
#: directory (`apptainer exec` runs as the invoking uid, so a root-owned
#: mode-0700 dir inside an image is routine) and a truncated recursive walk
#: exactly as readily as a missing library tree — recording the image as
#: cleanly scanned with an empty or partial inventory, which the digest-skip
#: then replayed on every scan for as long as the `.sif`'s bytes stayed the
#: same. Only the ordinary case is forgiven now, and it is forgiven by never
#: asking find about it.
#:
#: `set --` before the loop, and `"$@"` after it, because a filename is not
#: a word list: an image path containing a space must reach find as one
#: argument. `[ "$#" -eq 0 ] ||` is not optional either — a bare `find` with
#: no start point defaults to `.`, the collector's own working directory,
#: which apptainer bind-mounts writable.
_FIND_EXISTING_START_POINTS: Final = (
    'set --; '
    'for candidate in {start_points}; do [ -d "$candidate" ] && set -- "$@" "$candidate"; done; '
    '[ "$#" -eq 0 ] || find "$@" {predicate_arguments}'
)


def require_absolute_start_point(directory: str) -> str:
    """`directory` unchanged, or `ValueError` if it is not an absolute path.

    Every start point of every in-image `find` goes through here — the
    shared builder puts each one through as it quotes it — because
    `shlex.quote` defends *sh* and not find's own argument parsing: it
    returns `-delete` unquoted (a leading `-` needs no quoting), and GNU find
    given a predicate before any start point defaults the start point to
    `.` — which under `apptainer exec` is the collector's own working
    directory on the *host*, bind-mounted read-write along with `$HOME` and
    `/tmp`. The entries these builders render come from the image's own
    `$PATH`, so on a root anyone can drop a `.sif` onto, that is
    attacker-controlled data one quoting assumption away from `rm -rf`.

    `containers._absolute_path_entries` already drops such entries at the
    source, which makes this unreachable in production; it is stated here as
    well so the invariant lives where the command string is built and cannot
    be lost by a future caller that forgets to filter. A relative entry is
    not merely dangerous, it is meaningless — nothing resolves it inside the
    image.
    """
    if not PurePosixPath(directory).is_absolute():
        raise ValueError(f'find start point must be an absolute path: {directory!r}')
    return directory


def find_existing_start_points_command(
    start_points: Sequence[str], predicate_arguments: str
) -> tuple[str, str, str]:
    """`find` over whichever of `start_points` exist, through `sh`.

    The one place the script above is written down, shared with the
    container scanner's own listings (`containers.executables_find_command`,
    `containers.manpages_find_command`): a PATH entry absent from an image
    is as ordinary as a missing library tree — `/usr/local/sbin` is on
    almost every image's PATH and exists on few of them — and a listing that
    called that a failure called healthy images degraded, which kept them out
    of the scan cache, so a `.sif` whose bytes never change was re-hashed and
    re-probed on every scan forever.

    Start points arrive separately from `predicate_arguments` because only
    they may be sifted; a predicate belongs to every invocation. Each one is
    quoted and put through `require_absolute_start_point` here, at the one
    point where a directory becomes shell text.

    NOTE: an image with a directory that exists but cannot be read under
    PATH or MANPATH now marks itself degraded on every scan, so it is never
    cached and is fully re-probed each time. That cost is accepted: the
    alternative is publishing a truncated inventory as a complete one, and
    under full-snapshot semantics the entries it left out are deletions on
    the server. Where there is doubt, the catalogue keeps what it has.
    """
    quoted_start_points = ' '.join(
        shlex.quote(require_absolute_start_point(start_point)) for start_point in start_points
    )
    return (
        'sh',
        '-c',
        _FIND_EXISTING_START_POINTS.format(
            start_points=quoted_start_points, predicate_arguments=predicate_arguments
        ),
    )


def r_metadata_find_command(prefix: str) -> tuple[str, str, str]:
    """The in-image `find` that lists every R `DESCRIPTION` under `prefix`.

    Built here, beside the layout constants it renders, so adding a layout
    means one edit — the container scanner executes it verbatim, and its
    tests pin the exact string. Most of these four trees are absent from any
    given prefix, which is why the shared script sifts them rather than
    letting find complain about them. Start-point order mirrors
    `_r_library_roots` (site-library before library), though the scanner
    re-sorts — see `containers._r_metadata_sort_key`.

    Quoting and the absolute-path guard both live in
    `find_existing_start_points_command`, which is where these paths become
    shell text; the prefix itself is checked here as well, because a
    relative prefix is a caller's mistake worth naming before four start
    points are derived from it. Paths are joined with `PurePosixPath` so the
    root prefix `/` (derived from `/bin` on an image's PATH) renders `/lib`,
    not `//lib`.
    """
    require_absolute_start_point(prefix)
    roots = [
        str(PurePosixPath(prefix) / lib_dir / _R_SUBDIR / library_dir)
        for lib_dir in _LIB_DIR_NAMES
        for library_dir in _R_LIBRARY_DIR_NAMES
    ]
    return find_existing_start_points_command(
        roots, f'-maxdepth 2 -name {_R_METADATA_FILE} -type f'
    )


def python_metadata_find_command(prefix: str) -> tuple[str, str, str]:
    """The in-image `find` that lists every Python distribution's metadata.

    Same construction rules as `r_metadata_find_command`. `-type f` sits
    before the pattern group so it ANDs with the whole OR — that is what
    stops the bare `*.egg-info` pattern (the flat-file form) matching the
    `.egg-info` *directory*, whose `PKG-INFO` its own pattern handles.
    """
    require_absolute_start_point(prefix)
    roots = [str(PurePosixPath(prefix) / lib_dir) for lib_dir in _LIB_DIR_NAMES]
    patterns = ' -o '.join(f"-path '{pattern}'" for pattern in _PYTHON_METADATA_PATTERNS)
    return find_existing_start_points_command(
        roots, f"-maxdepth {_PYTHON_METADATA_MAX_DEPTH} -type f '(' {patterns} ')'"
    )
