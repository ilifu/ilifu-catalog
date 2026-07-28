"""Shared parsing for man page filenames.

Both `modules.py` (reading pages off local MANPATH directories) and
`containers.py` (reading pages from inside a `.sif` image via `find`/`cat`)
need to turn a bare filename like ``blast.1.gz`` into the ``(name, section)``
shape the snapshot contract wants. Keeping the one regex here means both
scanners agree on what counts as a man page.
"""

from __future__ import annotations

import re

MIN_MAN_SECTION = 1
MAX_MAN_SECTION = 9

# A man page filename is `<name>.<section digit>[<subsection letters>]`,
# optionally gzip-compressed. Subsection letters (`perlfunc.3pm`) are part of
# the on-disk name but not the contract's section field, which is a bare
# 1-9 int, so they are matched and discarded.
_MANPAGE_FILENAME_RE = re.compile(r'^(?P<name>.+)\.(?P<section>[1-9])[A-Za-z]*$')


def parse_manpage_filename(filename: str) -> tuple[str, int] | None:
    """Split `filename` into `(page name, section number)`, or `None` if unrecognised."""
    stem = filename[:-3] if filename.endswith('.gz') else filename
    match = _MANPAGE_FILENAME_RE.match(stem)
    if match is None:
        return None
    return match.group('name'), int(match.group('section'))
