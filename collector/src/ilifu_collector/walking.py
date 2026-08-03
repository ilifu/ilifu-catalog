"""Directory walking that survives what shared cluster storage does to it.

Every filesystem call the collector makes runs against storage it does not
own, where a directory it cannot read is ordinary rather than exceptional.
The rule throughout is the same: **losing one directory is a far better
outcome than losing a root's whole catalogue**, which is what an escaping
`OSError` costs — and costs silently from the caller's point of view, because
the scan simply stops partway with a traceback.

The subtlety these wrap is that the obvious spellings are not total.
`Path.is_file()` looks like a boolean test and reads like one, but it swallows
only ENOENT and ENOTDIR — **EACCES it re-raises**. So the ordinary question
"is there a DESCRIPTION in here" throws from inside an unreadable directory,
from a line nobody reads as a failure point. `Path.iterdir()` and `Path.glob()`
are the same.

Shared by `libraries.py`, `modules.py` and `containers.py` because all three
walk the same storage in the same scan, and it was the asymmetry between the
first two — one hardened, one not — that let a single EACCES take down a
~1400-package scan. The first two compose `sorted_children` at fixed, known
depths; `containers.py` is the one client whose tree has no fixed shape, which
is what `sorted_descendant_files` exists for.
"""

from __future__ import annotations

import logging
from fnmatch import fnmatch
from pathlib import Path

logger = logging.getLogger(__name__)


def sorted_children(directory: Path, pattern: str = '*') -> list[Path]:
    """`directory`'s matching children in a stable order, or nothing if unreadable.

    Sorted rather than in `os.scandir` order because walk order reaches the
    snapshot: an inventory that came back in a different sequence on each
    scan would write a change event for an install nobody had touched.
    """
    try:
        return sorted(directory.glob(pattern))
    except OSError as error:
        logger.warning('could not list %s: %s', directory, error)
        return []


def is_walkable_directory(path: Path) -> bool:
    """Whether `path` is a directory worth descending into: a real one, not a symlink.

    Symlinked directories are deliberately not walked: a `latest -> 6.5/`
    convenience link would republish every version under a phantom package,
    and a cycle of them would never terminate. Refusing all of them is also
    what makes a depth cap unnecessary — with no symlinks followed, a POSIX
    tree is finite and acyclic. `is_symlink` is asked first because it does
    not follow the link, so a broken one never raises from `is_dir`.
    """
    try:
        return not path.is_symlink() and path.is_dir()
    except OSError as error:
        logger.warning('could not read %s: %s', path, error)
        return False


def sorted_descendant_files(directory: Path, name_pattern: str = '*') -> list[Path]:
    """Every regular file under `directory`, at any depth, whose *name* matches.

    The recursive counterpart to `sorted_children`, with the same posture:
    a subdirectory that cannot be listed is logged and costs only its own
    subtree, never the walk. Unlike `sorted_children`'s path-glob `pattern`,
    `name_pattern` matches the file's name alone — each directory is listed
    once (`sorted_children(current)`) and partitioned, rather than listed a
    second time per pattern, because on shared cluster storage every extra
    listing is a metadata round trip.

    Iterative on purpose: the tree's depth is whatever the cluster's users
    made it, and a worklist cannot blow the interpreter's stack. The result
    is sorted by full path — independent of traversal order — because walk
    order reaches the snapshot (see `sorted_children`).
    """
    found = []
    to_visit = [directory]
    while to_visit:
        current = to_visit.pop()
        for child in sorted_children(current):
            if is_walkable_directory(child):
                to_visit.append(child)
            elif fnmatch(child.name, name_pattern) and is_readable_file(child):
                found.append(child)
    return sorted(found)


def is_readable_file(path: Path) -> bool:
    """Whether `path` is a regular file, treating "cannot tell" as no."""
    try:
        return path.is_file()
    except OSError as error:
        logger.warning('could not read %s: %s', path, error)
        return False


def is_executable_file(path: Path) -> bool:
    """Whether `path` is a regular file with any execute bit set.

    Two calls that can each raise EACCES — the `is_file` test and the `stat`
    for the mode — which is why this exists rather than the expression it
    replaces.
    """
    try:
        return path.is_file() and bool(path.stat().st_mode & 0o111)
    except OSError as error:
        logger.warning('could not read %s: %s', path, error)
        return False
