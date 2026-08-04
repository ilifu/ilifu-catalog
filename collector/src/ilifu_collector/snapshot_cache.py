"""Persist the last uploaded scan per root, so the container digest-skip engages.

`scan_container_root` has always accepted `previous_versions` — a mapping
from image path to the `VersionPayload` a prior scan produced, letting an
image whose digest is unchanged skip every `apptainer exec` — but nothing
persisted a prior scan between runs, so the parameter existed and the skip
never fired. This module is the persistence: after each *accepted* upload
the scanned packages are written to a per-`(root, kind)` JSON file on the
collector's own node, and the next scan reads it back. Chosen over a
server endpoint deliberately: reusing an unchanged image needs the whole
prior payload (binaries, man page roff), which the server would have to
reconstruct and ship back — roughly re-downloading what this node already
had.

Failure posture: the cache is an optimisation, never a correctness input.
Every read or write error is a warning and an empty answer — a lost cache
costs one full rescan; an unwritable one costs the *next* scan its skip —
and the scan itself never fails on it. Saving happens only after the
server accepts the upload, so a refused snapshot cannot poison the next
scan's previous-versions with payloads the server never received — and
acceptance is not application, so `cli.run_scan` additionally declines to
save a scan that found nothing, which the server accepts up front and
refuses later, in the background apply this collector never observes.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from pathlib import Path
from typing import Final

from pydantic import ValidationError

from ilifu_contracts.snapshot import PackagePayload, VersionPayload

logger = logging.getLogger(__name__)

#: Bumped whenever the scanner records something older payloads lack, so the
#: digest-skip cannot reuse them. A cached payload from an older collector
#: validates perfectly — that is exactly the trap: when library scanning
#: landed, every pre-upgrade payload carried `libraries=[]`, and without this
#: marker an unchanged image would have reused it forever, producing nothing
#: on exactly the roots the feature was built for, with no error anywhere.
#: The cost of a bump is one full rescan per container root. (1 = the
#: unmarked, pre-library-scan file; 2 = before degraded payloads were kept
#: out of the cache, so a 2 file may hold empty probe-failure payloads the
#: digest-skip would replay forever; 3 = before the definition file was
#: recorded, so its payloads carry none and the digest-skip would replay that
#: absence forever.)
CACHE_FORMAT: Final = 4
_FORMAT_KEY: Final = 'format'


def default_cache_dir() -> Path:
    """`$XDG_CACHE_HOME/ilifu-collector`, falling back to `~/.cache`."""
    xdg_cache_home = os.environ.get('XDG_CACHE_HOME')
    base = Path(xdg_cache_home) if xdg_cache_home else Path.home() / '.cache'
    return base / 'ilifu-collector'


def cache_file_for(root: Path, kind: str, cache_dir: Path | None = None) -> Path:
    """Where `(root, kind)`'s last scan lives.

    The digest keys the file; the kind prefix is only there so a human
    listing the directory can tell module and container caches apart.
    """
    digest = hashlib.sha256(f'{kind}:{root}'.encode()).hexdigest()[:16]
    return (cache_dir or default_cache_dir()) / f'{kind}-{digest}.json'


def load_previous_versions(
    root: Path, kind: str, cache_dir: Path | None = None
) -> dict[str, VersionPayload]:
    """The last uploaded scan's versions, keyed by image path — or nothing.

    "Nothing" covers every failure: no cache yet, unreadable file, corrupt
    JSON, a payload the current contract no longer validates (a collector
    upgrade straddling a contract change). Each is one full rescan, which
    is always a safe answer.
    """
    cache_file = cache_file_for(root, kind, cache_dir)
    try:
        raw = json.loads(cache_file.read_text())
        if not isinstance(raw, dict):
            # An explicit check rather than letting `.get` raise
            # `AttributeError`: widening the except tuple to cover that would
            # also silence a genuine collector bug (an `AttributeError` out
            # of payload construction) as "unreadable cache" — a permanent
            # full-rescan-per-scan with nothing to debug from.
            raise ValueError(f'cache root is a JSON {type(raw).__name__}, not an object')
        if raw.get(_FORMAT_KEY) != CACHE_FORMAT:
            # INFO, not WARNING: this is the expected event once per
            # collector upgrade, and the cost is one full rescan.
            logger.info(
                'ignoring scan cache %s: cache format %r, this collector writes %r',
                cache_file,
                raw.get(_FORMAT_KEY),
                CACHE_FORMAT,
            )
            return {}
        packages = [PackagePayload.model_validate(entry) for entry in raw['packages']]
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, KeyError, TypeError, ValidationError) as error:
        logger.warning('ignoring unreadable scan cache %s: %s', cache_file, error)
        return {}
    return {
        version.image_path: version
        for package in packages
        for version in package.versions
        if version.image_path is not None
    }


def save_scan(
    root: Path, kind: str, packages: list[PackagePayload], cache_dir: Path | None = None
) -> None:
    """Record `packages` as `(root, kind)`'s last uploaded scan.

    Written to a sibling temp file and `os.replace`d, so a scan killed
    mid-write leaves the previous cache intact rather than a truncated
    JSON the next run has to throw away.
    """
    cache_file = cache_file_for(root, kind, cache_dir)
    payload = {
        _FORMAT_KEY: CACHE_FORMAT,
        'root': str(root),
        'kind': kind,
        'packages': [package.model_dump(mode='json') for package in packages],
    }
    try:
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        temp_file = cache_file.with_suffix('.json.tmp')
        temp_file.write_text(json.dumps(payload))
        os.replace(temp_file, cache_file)
    except OSError as error:
        logger.warning('could not write scan cache %s: %s', cache_file, error)
