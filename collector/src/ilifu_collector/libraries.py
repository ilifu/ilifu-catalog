"""Read the R libraries and Python distributions installed under a prefix.

A module version's prefix is not just a place binaries come from — for `R` and
`python` it is also where several hundred libraries live, and those are what
people actually search for. Nothing in the catalogue is *named* `ggplot2` or
`numpy`; they live inside `R/4.4.1` and `python/3.13.2`, and the answer to
someone typing one of them is `module load python/3.13.2`.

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
from pathlib import Path
from typing import Final, Literal

from ilifu_collector.walking import is_readable_file, sorted_children
from ilifu_contracts.snapshot import LibraryPayload

logger = logging.getLogger(__name__)

#: Mirrors `LibraryPayload.ecosystem`. Spelled as the literal type rather
#: than `str` so mypy checks the one call that has to agree with the
#: contract, which a `# type: ignore` on that line used to hide.
Ecosystem = Literal['r', 'python']

ECOSYSTEM_R: Final[Ecosystem] = 'r'
ECOSYSTEM_PYTHON: Final[Ecosystem] = 'python'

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
_R_NAME_FIELD: Final = 'package'

_PYTHON_INTERPRETER_GLOB: Final = 'python*'
_SITE_PACKAGES: Final = 'site-packages'
_DIST_INFO_SUFFIX: Final = '.dist-info'
_DIST_INFO_METADATA: Final = 'METADATA'
_EGG_INFO_SUFFIX: Final = '.egg-info'
_EGG_INFO_METADATA: Final = 'PKG-INFO'
_PYTHON_NAME_FIELD: Final = 'name'

_VERSION_FIELD: Final = 'version'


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
            library = _library_from(metadata_file, ECOSYSTEM_R, _R_NAME_FIELD)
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
                library = _library_from(metadata_file, ECOSYSTEM_PYTHON, _PYTHON_NAME_FIELD)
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


def _library_from(
    metadata_file: Path, ecosystem: Ecosystem, name_field: str
) -> LibraryPayload | None:
    fields = _read_metadata_headers(metadata_file)
    name = fields.get(name_field, '').strip()
    version = fields.get(_VERSION_FIELD, '').strip()
    if not name or not version:
        # Skipped rather than guessed at: an entry that cannot say what it is
        # or which version it is has no value in a catalogue whose entire
        # purpose is answering exactly that.
        logger.warning('incomplete library metadata in %s', metadata_file)
        return None
    return LibraryPayload(ecosystem=ecosystem, name=name, version=version)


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
            for raw_line in stream:
                line = raw_line.rstrip('\n')
                if not line.strip():
                    break
                if line[:1] in ' \t':
                    continue
                field_name, separator, value = line.partition(':')
                if separator:
                    fields.setdefault(field_name.strip().lower(), value.strip())
    except OSError as error:
        logger.warning('could not read library metadata %s: %s', path, error)
    return fields
