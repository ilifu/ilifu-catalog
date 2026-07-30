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

Shared by `libraries.py` and `modules.py` because both walk the same storage
in the same scan, and it was the asymmetry between them — one hardened, one
not — that let a single EACCES take down a ~1400-package scan.
"""

from __future__ import annotations

import logging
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
