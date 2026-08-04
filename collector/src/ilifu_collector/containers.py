"""Scan a container root into snapshot payloads.

Discovery is a recursive `*.sif` walk of the root: an image at any depth is
found, its package is its parent directory's name and its version the
filename's stem — so the recommended `<root>/<name>/<version>.sif` layout
(mirroring `modules.py`'s `<root>/<name>/<version>.lua`) means exactly what
it always has, and deeper trees name by nearest folder. An image sitting in
the root itself is named after its own stem rather than dropped. Directory
symlinks are not descended (a `latest -> 6.5/` link would republish every
version under a phantom package, and a cycle would never terminate), and
when two files claim the same (package, version), the first in path-sorted
walk order wins with a warning — the snapshot contract refuses duplicates
outright, so the alternative is the whole root's scan aborting on one stray
file.

Unlike modules, nothing here is readable
straight off disk except the image file itself (hashed for its digest) —
`$PATH`, `$MANPATH`, directory listings, man page text and the image's own
definition file (`apptainer inspect --deffile`, read last, once every listing
has succeeded) all live *inside* the image, so every one of those goes
through the injected `ContainerRuntime` rather than a filesystem call. That
is what lets this module's tests run without apptainer installed: they pass
a `FakeContainerRuntime` instead.

An image whose digest has not changed since the last scan is not re-entered
at all — its previously-produced `VersionPayload` is reused verbatim. This
matters because entering an image is a subprocess spawn per command (PATH,
MANPATH, one `find` per directory, one `cat`/`zcat` per man page): at
container-root scale, skipping unchanged images is the difference between a
rescan touching a handful of new images and one re-execing every image on
the root.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Final, NoReturn

from ilifu_collector.libraries import (
    ECOSYSTEM_PYTHON,
    ECOSYSTEM_R,
    PREFIX_BIN_DIR_NAMES,
    Ecosystem,
    find_existing_start_points_command,
    library_from_metadata_text,
    python_metadata_find_command,
    r_library_rank,
    r_metadata_find_command,
)
from ilifu_collector.manpage_naming import parse_manpage_filename
from ilifu_collector.runtime import ContainerExecutionError, ContainerRuntime
from ilifu_collector.walking import sorted_descendant_files
from ilifu_contracts.snapshot import (
    BinaryPayload,
    LibraryPayload,
    ManPagePayload,
    PackagePayload,
    VersionPayload,
)

logger = logging.getLogger(__name__)

_PATH_COMMAND = ('sh', '-c', 'echo $PATH')
_MANPATH_COMMAND = ('sh', '-c', 'echo $MANPATH')
_IMAGE_NAME_PATTERN = '*.sif'


class ContainerRootNotFoundError(Exception):
    """Raised when a configured container root does not exist on disk."""


class UntrustworthyImageScanError(Exception):
    """Raised when an image still on disk cannot be represented truthfully.

    Under full-snapshot semantics both of the alternatives are a *deletion*:
    an image omitted from the snapshot loses its version (and its package,
    when it was the only one), and an image uploaded with empty listings
    loses every binary, library and man page it had. So an image still on
    disk may appear in a snapshot only as a payload we actually trust — a
    fresh successful scan, or the payload of a previous successful one. With
    neither, no truthful snapshot of the root can be built, so none is: the
    scan stops, nothing is uploaded, and the catalogue is left exactly as it
    was. Only a file genuinely gone from disk becomes a removal — missed by
    the discovery walk, or found by it and answering ENOENT at the hash a
    moment later, which is what a deploy replacing an image mid-scan looks
    like.

    This reverses an earlier property — "a container root's scan always
    survives its worst image" — deliberately. A scan that stops is
    recoverable in a sentence; a catalogue that silently empties is not.
    """


class _ProbeFailures:
    """What failed while building one image's payload, in two grades.

    A failed **listing** — a `find` that errored, a PATH or MANPATH probe
    that did not answer — leaves the inventory itself untrustworthy: what is
    missing from it is unknown, so uploading it deletes whatever the failed
    command would have named. The payload is discarded outright, so the only
    question left is whether there is a trusted one to put in its place. A
    failed **read** of one man page or one metadata file costs exactly the
    item the listing already named, every other entry is still sound, and the
    payload is kept — with a known hole in it, which is what keeps it out of
    the scan cache.
    """

    def __init__(self) -> None:
        self.degraded = False
        self.listing_failed = False

    def mark_unreadable_item(self) -> None:
        self.degraded = True

    def mark_untrustworthy_listing(self) -> None:
        self.degraded = True
        self.listing_failed = True

    def superseded_by_a_trusted_scan(self) -> None:
        """The payload these failures describe was dropped for a cached one.

        Nothing recorded here applies to what `_scan_image` returns instead —
        a previously *trusted* payload, carrying its own `image_digest`, the
        digest of the bytes that actually produced its listings. Caching that
        is neither a lie nor a trap: if the image was rebuilt the digest no
        longer matches the file and the next scan re-probes regardless, and
        if it was not, this is the last good scan of exactly these bytes.
        The digest-`OSError` branch in `scan_container_root` reuses and caches
        on that reasoning already.

        Excluding it instead dropped the payload from the cache it came from,
        so a second consecutive failure had nothing left to fall back on and
        `_refuse_to_misreport` stopped the whole root — one flaky image taking
        its healthy siblings' upload with it, two scans later.
        """
        self.degraded = False
        self.listing_failed = False


@dataclass(frozen=True)
class ContainerScanResult:
    """A root's scanned packages, plus which images scanned incompletely.

    `packages` is what gets *uploaded*, and every image still on disk is in
    it: under full-snapshot semantics an omitted image is a removal, so a
    transiently broken one must not flap out of the catalogue. Read "still on
    disk" strictly — an image that answers ENOENT at the hash is gone, and is
    omitted on purpose so the server retires it. What this is never allowed
    to contain is a payload nobody trusts: an image whose listings failed
    appears as the last scan that succeeded, or the scan raises rather than
    build this object at all.

    `cacheable_packages` is what `save_scan` may keep: `packages` minus every
    version this scan *built* around a known gap — an unreadable man page or
    metadata file, a PATH entry refused for being relative. Such a payload's
    listings reflect the failure while its `image_digest` reflects the file,
    and a `.sif`'s bytes never change, so a cached copy would satisfy the
    digest-skip on every later scan and the gap would be permanent.

    A payload *reused* from an earlier scan does belong in the cache, even
    though the scan that returned it failed: it carries its own original
    digest, so it describes content that genuinely produced those listings,
    and caching it is what leaves the next scan a fallback to use in turn —
    see `_ProbeFailures.superseded_by_a_trusted_scan`.

    Both lists are built by the scan loop, which knows per version which one
    it is, rather than derived from each other afterwards: matching payloads
    against a set of path strings made the whole rule rest on two
    independently-produced spellings of the same path staying equal, and the
    day one is normalised and the other is not, a payload built around a gap
    is cached and the gap becomes permanent — silently, which is the one
    failure this distinction exists to prevent.

    `degraded_image_paths` names the same versions as the difference between
    the two lists, and is kept for reporting.
    """

    packages: list[PackagePayload]
    cacheable_packages: list[PackagePayload]
    degraded_image_paths: frozenset[str]


def scan_container_root(
    root: Path,
    runtime: ContainerRuntime,
    previous_versions: Mapping[str, VersionPayload] | None = None,
) -> ContainerScanResult:
    """Scan every `*.sif` image under `root`, at any depth, into packages.

    Naming, symlink and collision rules are the module docstring's.
    `previous_versions` maps an image's path (as `str`) to the `VersionPayload`
    produced for it on a prior scan; an image whose digest still matches is
    reused unchanged rather than re-entered via `runtime`. Images whose
    payloads this scan *built* around a known gap are named in the result's
    `degraded_image_paths`, and are the versions `ContainerScanResult`'s
    `cacheable_packages` leaves out — which is also where a payload reused
    from a prior scan is explained as not being one of them.
    """
    if not root.is_dir():
        raise ContainerRootNotFoundError(f'container root does not exist: {root}')

    known_versions = previous_versions or {}
    packages = []
    cacheable_packages = []
    degraded_image_paths: set[str] = set()
    for name, discovered in sorted(_discover_images(root).items()):
        versions = []
        cacheable_versions = []
        for _, image_path in sorted(discovered.items()):
            previous_version = known_versions.get(str(image_path))
            # An image that is still there but cannot be hashed gets the same
            # one rule as an image that cannot be listed: reuse the last scan
            # we trust, or refuse to build the snapshot at all. A transient
            # read blip (EIO, a stale NFS handle mid-hash) must not become a
            # catalogue *removal*, and skipping the image is exactly that —
            # which is not a rare path: a `CACHE_FORMAT` bump empties
            # `load_previous_versions` for one scan, so every image on the
            # root sits here on the first run after a collector upgrade.
            try:
                digest = _compute_digest(image_path)
            except FileNotFoundError as error:
                # Ordered before the `OSError` clause below because it is a
                # subclass of it, and it is the one read failure where absence
                # is the truth: the file is gone, so omitting it says exactly
                # what happened and the server retires the version. An image
                # replaced or removed between the discovery walk and the hash
                # is routine on a deploy (`rsync`, a `singularity build`
                # writing over the file), and refusing cost the whole run and
                # a failed unit every time one did. Every other `OSError`
                # means the file is *there* and unreadable — a different
                # claim, and still not one a removal may be built on.
                logger.warning(
                    'container image %s is gone (%s); leaving it out of the snapshot, '
                    'so the catalogue retires it',
                    image_path,
                    error,
                )
                continue
            except OSError as error:
                if previous_version is None:
                    _refuse_to_misreport(image_path, f'its digest could not be read ({error})')
                logger.warning(
                    'could not read container image %s (%s); reusing its last uploaded scan',
                    image_path,
                    error,
                )
                versions.append(previous_version)
                cacheable_versions.append(previous_version)
                continue
            failures = _ProbeFailures()
            version = _scan_image(image_path, runtime, digest, previous_version, failures)
            versions.append(version)
            if failures.degraded:
                degraded_image_paths.add(str(image_path))
            else:
                cacheable_versions.append(version)
        if versions:
            packages.append(PackagePayload(name=name, versions=versions))
        if cacheable_versions:
            cacheable_packages.append(PackagePayload(name=name, versions=cacheable_versions))
    return ContainerScanResult(
        packages=packages,
        cacheable_packages=cacheable_packages,
        degraded_image_paths=frozenset(degraded_image_paths),
    )


def _discover_images(root: Path) -> dict[str, dict[str, Path]]:
    """Package name → version → image path, first in sorted walk order winning.

    Dedup happens here, *before* any image is entered: the snapshot contract
    raises on a duplicate (package, version), so a collision left in place
    aborts the whole root's scan — and scanning the loser first would spend
    a full-file hash plus several `apptainer exec` spawns on a payload that
    is then discarded.
    """
    images: dict[str, dict[str, Path]] = {}
    for image_path in sorted_descendant_files(root, _IMAGE_NAME_PATTERN):
        try:
            legacy = _is_legacy_image_format(image_path)
        except OSError as error:
            # An unreadable image is discovered anyway. This is the first
            # read of the file, so a blip (EIO, a stale NFS handle) lands
            # here before the hash — and skipping would silently drop the
            # image, which full-snapshot semantics turn into a *removal*.
            # The hash a moment later reads the same file and routes it to
            # the one rule for an image that cannot be read: reuse its
            # cached payload, or refuse the whole snapshot when there is none.
            # Still warned here: when the blip heals before the hash this is
            # the only trace it left — and the one case where a legacy file
            # gets exec'd unsniffed.
            logger.warning('could not sniff container image %s: %s', image_path, error)
            legacy = False
        if legacy:
            logger.warning(
                'skipping legacy Singularity image %s: apptainer would convert it to a '
                'sandbox under /tmp on every exec (slow, and refused on hardened nodes); '
                'rebuild it as SIF to catalogue it',
                image_path,
            )
            continue
        name = _package_name_for(image_path, root)
        versions = images.setdefault(name, {})
        if image_path.stem in versions:
            logger.warning(
                'ignoring duplicate container image %s: %s/%s already provided by %s',
                image_path,
                name,
                image_path.stem,
                versions[image_path.stem],
            )
            continue
        versions[image_path.stem] = image_path
    return images


def _package_name_for(image_path: Path, root: Path) -> str:
    """The parent directory's name, or the image's own stem for one in the root.

    The equality test is safe because every path here was built by joining
    onto `root` inside the walker, so a root-level image's parent *is* `root`,
    normalisation and all.
    """
    return image_path.stem if image_path.parent == root else image_path.parent.name


#: Squashfs ('hsqs') and a raw ext2/3 filesystem (0xEF53 at superblock offset
#: 1080) — the two shapes legacy Singularity images take. A blocklist of
#: formats known to trigger apptainer's convert-to-sandbox path, deliberately
#: not an allowlist requiring SIF magic: an unrecognised file fails its probes
#: fast, which is honest, while conversion burns minutes of CPU per exec and
#: needs /tmp. The SIF magic *is* still checked, but in the other direction —
#: a file that carries it is a SIF regardless of what its descriptor region
#: holds at offset 1080, where UUIDs and free-form descriptor names can
#: collide with the two ext bytes on a valid image.
#:
#: Neither magic is at a fixed *file* offset, which is the whole difficulty:
#: since 2.4 Singularity prepends `#!/usr/bin/env run-singularity\n` so an
#: image can be executed directly, and the filesystem begins after it. On the
#: real ilifu root all 179 images carry that header — 171 SIF, 8 squashfs —
#: and *none* has `hsqs` at offset 0, so sniffing there recognised no legacy
#: image at all and every one of the 8 was still converted per exec. SIF is
#: the exception: its launch field is a fixed 32 bytes, so its magic really
#: is at 32.
_SIF_MAGIC_OFFSET: Final = 32
_SIF_MAGIC: Final = b'SIF_MAGIC'
_SQUASHFS_MAGIC: Final = b'hsqs'
_EXT_SUPERBLOCK_MAGIC_OFFSET: Final = 1080
_EXT_SUPERBLOCK_MAGIC: Final = b'\x53\xef'
_LAUNCH_HEADER_MARKER: Final = b'#!'
_LAUNCH_HEADER_TERMINATOR: Final = b'\n'
#: Generous next to the 31 bytes the real header takes, and bounded so a
#: binary whose first bytes happen to be `#!` cannot send the search into the
#: filesystem itself looking for a newline.
_LAUNCH_HEADER_MAX_LENGTH: Final = 64
_SNIFF_LENGTH: Final = (
    _LAUNCH_HEADER_MAX_LENGTH + _EXT_SUPERBLOCK_MAGIC_OFFSET + len(_EXT_SUPERBLOCK_MAGIC)
)


def _filesystem_offset(head: bytes) -> int:
    """Where the image's filesystem starts: 0, or past a `#!` launch header.

    The header is a real shebang line — `run-singularity` execs the image —
    so it ends at the first newline, and what follows is the filesystem (SIF
    pads to 32 first; the legacy formats do not pad at all).
    """
    if not head.startswith(_LAUNCH_HEADER_MARKER):
        return 0
    terminator = head.find(_LAUNCH_HEADER_TERMINATOR, 0, _LAUNCH_HEADER_MAX_LENGTH)
    return 0 if terminator == -1 else terminator + 1


def _is_legacy_image_format(image_path: Path) -> bool:
    """Whether `image_path` is a pre-SIF Singularity image, whatever its name.

    Sniffed by content because the production case is exactly a legacy image
    *renamed* `.sif`. Raises `OSError` rather than guessing when the file
    cannot be read; the caller warns, assumes SIF, and leaves the unreadable
    file to the digest read's one rule — reuse the cached payload, or refuse
    the snapshot.

    Each magic is looked for at both candidate starts — the file's own, and
    past a launch header — rather than searched for anywhere in the head: a
    two-byte value like the ext magic matches often enough by chance that a
    free search would skip real images, and a filesystem's magic is at a
    known offset into *it*, not wherever it happens to appear.
    """
    with image_path.open('rb') as image_file:
        head = image_file.read(_SNIFF_LENGTH)
    if head[_SIF_MAGIC_OFFSET : _SIF_MAGIC_OFFSET + len(_SIF_MAGIC)] == _SIF_MAGIC:
        return False
    starts = {0, _filesystem_offset(head)}
    return any(
        head[start : start + len(_SQUASHFS_MAGIC)] == _SQUASHFS_MAGIC
        or head[
            start + _EXT_SUPERBLOCK_MAGIC_OFFSET : start
            + _EXT_SUPERBLOCK_MAGIC_OFFSET
            + len(_EXT_SUPERBLOCK_MAGIC)
        ]
        == _EXT_SUPERBLOCK_MAGIC
        for start in starts
    )


def _refuse_to_misreport(image_path: Path, reason: str) -> NoReturn:
    """Abandon the whole root's scan rather than misrepresent one image.

    Both raise sites word it identically on purpose — the operator meets
    this message once, in a systemd timer's log, and it has to carry
    everything the decision needs: which image, why the scan could not
    describe it, that nothing was uploaded, and which of the two remedies
    applies.
    """
    raise UntrustworthyImageScanError(
        f'cannot scan container image {image_path}: {reason}, and no previous scan of it '
        'is cached. Nothing was uploaded and the catalogue is unchanged, because a '
        'snapshot built without it would delete its binaries, libraries and man pages. '
        'If the image is gone, delete it from the root and the next scan will retire it; '
        'if it is broken, rebuild it.'
    )


def _reuse_the_last_trusted_scan(
    image_path: Path, previous_version: VersionPayload | None
) -> VersionPayload:
    """The last scan of `image_path` that succeeded, or refuse to build one.

    Returned **verbatim**, its own `image_digest` included, and that is the
    point rather than an oversight: those listings describe the contents of
    *that* digest, so carrying the current one would be a lie the digest-skip
    then believes forever. A stale digest is what makes the next scan
    re-probe.
    """
    if previous_version is None:
        _refuse_to_misreport(image_path, 'its contents could not be listed')
    logger.warning(
        'could not list the contents of container image %s; reusing its last uploaded scan',
        image_path,
    )
    return previous_version


def _scan_image(
    image_path: Path,
    runtime: ContainerRuntime,
    digest: str,
    previous_version: VersionPayload | None,
    failures: _ProbeFailures,
) -> VersionPayload:
    if previous_version is not None and previous_version.image_digest == digest:
        return previous_version

    payload = _probe_image(image_path, runtime, digest, failures)
    if payload is None or failures.listing_failed:
        # Anything built on a failed listing is discarded here, whether the
        # listing that failed was the first probe or the last `find`: what is
        # missing from it is unknown, and every entry it did not name would
        # be uploaded as a deletion.
        reused = _reuse_the_last_trusted_scan(image_path, previous_version)
        failures.superseded_by_a_trusted_scan()
        return reused
    return payload


def _probe_image(
    image_path: Path, runtime: ContainerRuntime, digest: str, failures: _ProbeFailures
) -> VersionPayload | None:
    """Everything the image itself reports, or None once a listing has failed.

    Whether a *returned* payload is usable is `_scan_image`'s question, not
    this one's: a `cat` that failed halfway through leaves a payload that
    looks perfectly well-formed, and only `failures` says otherwise. A failed
    **listing** is different, because it settles the answer on the spot — the
    payload will be discarded for the last trusted scan whatever else is
    found — so nothing more is asked. That matters at 60s an exec: an image
    whose every command hangs used to answer `echo $PATH` and then run every
    remaining `find` and `cat`, hundreds of them on a conda image, to build a
    payload the caller threw away.
    """
    try:
        path_dirs = _absolute_path_entries(
            runtime.exec_capture(image_path, _PATH_COMMAND), 'PATH', image_path, failures
        )
    except ContainerExecutionError as error:
        # Nothing else is worth attempting once the image will not answer
        # `echo $PATH`: on the pathological case this exists for — an image
        # whose every exec hangs to the timeout — carrying on would spend a
        # minute per remaining probe to build a payload the caller discards.
        logger.warning('could not probe %s for PATH: %s', image_path, error)
        failures.mark_untrustworthy_listing()
        return None

    try:
        manpath_dirs = _absolute_path_entries(
            runtime.exec_capture(image_path, _MANPATH_COMMAND), 'MANPATH', image_path, failures
        )
    except ContainerExecutionError as error:
        # Still probed separately from PATH, though both end the probe: the
        # warning naming MANPATH specifically is what tells an operator which
        # half of the image would not answer.
        logger.warning('could not probe %s for MANPATH: %s', image_path, error)
        failures.mark_untrustworthy_listing()
        return None

    env: dict[str, list[str]] = {}
    if path_dirs:
        env['PATH'] = path_dirs
    if manpath_dirs:
        env['MANPATH'] = manpath_dirs

    # Written as loops rather than the comprehensions they were, because the
    # answer can be settled partway through: one PATH directory's `find`
    # failing decides the image, and the directories after it — and the whole
    # man walk and library scan below — are execs spent on a payload already
    # certain to be discarded.
    binaries = []
    for directory in path_dirs:
        binaries.extend(_list_executables(image_path, runtime, directory, failures))
        if failures.listing_failed:
            return None

    manpages = []
    for directory in manpath_dirs:
        manpages.extend(_read_manpages(image_path, runtime, directory, failures))
        if failures.listing_failed:
            return None

    libraries = _scan_libraries(image_path, runtime, path_dirs, failures)
    if failures.listing_failed:
        # Hoisted out of the constructor call below so the def file is read
        # only once every listing has succeeded: `apptainer inspect` costs a
        # container exec of its own on an image whose SIF carries no
        # inspect-metadata descriptor, and this payload is already certain
        # to be discarded for the last trusted scan.
        return None

    return VersionPayload(
        version=image_path.stem,
        image_path=str(image_path),
        image_digest=digest,
        env=env,
        binaries=binaries,
        manpages=manpages,
        libraries=libraries,
        deffile=_read_deffile(image_path, runtime, failures),
    )


def _read_deffile(
    image_path: Path, runtime: ContainerRuntime, failures: _ProbeFailures
) -> str | None:
    """The image's definition file, '' when it has none, None when unreadable.

    The three values are the contract's (`VersionPayload.deffile`), and the
    difference between the last two is the whole point: '' is a fact the
    catalogue states — apptainer looked and the image records nothing — while
    None is an admission that this scan does not know, on which the server
    keeps whatever it already had rather than erasing it.

    A failure here is an *item* failure, not a listing one. Nothing else in
    the payload depends on it and no inventory entry is missing because of
    it, so discarding a complete scan over it would cost far more than it
    saves — but it must still degrade the payload, because a `.sif`'s bytes
    never change: cached with a hole here, the digest-skip would replay that
    hole forever.

    Stripped because apptainer's two lookup paths disagree about trailing
    newlines (the SIF descriptor is printed with one appended, the in-image
    `cat` is right-trimmed first), and a value that flapped between scans of
    an unchanged image would write an "updated: definition file" change event
    every night, for ever.
    """
    try:
        return runtime.inspect_deffile(image_path).strip()
    except ContainerExecutionError as error:
        logger.warning('could not read the definition file of %s: %s', image_path, error)
        failures.mark_unreadable_item()
        return None


def _install_prefixes(path_dirs: list[str]) -> list[str]:
    """Install prefixes named by the image's own PATH, in PATH order, deduped.

    Per entry, the same rule as `modules._derive_prefix` (via the shared
    `PREFIX_BIN_DIR_NAMES`): an entry named `bin` or `sbin` is
    `<prefix>/bin`-shaped, so its parent is the prefix; any other entry is
    treated as a prefix itself — real installs (`git-lfs`, `gocryptfs`) drop
    executables at the top of their prefix, and a wrapper-script directory
    simply has nothing under it for a library scan to find.

    Deliberately *without* `modules.py`'s system-prefix exclusion, and this
    is the difference that makes container library scanning work at all:
    that exclusion stops a module claiming the *host's* libraries, but
    inside an image `/usr/local` IS the payload — rocker images put R at
    `/usr/local/lib/R/site-library`, conda images at
    `/opt/conda/lib/python3.x/site-packages`. PATH order is kept because it
    is the precedence order: when two prefixes carry the same distribution,
    the first on PATH is the copy the image's own interpreter imports, and
    `_scan_libraries`' first-seen-wins dedup turns that into the answer.
    """
    prefixes = []
    for directory in path_dirs:
        entry = PurePosixPath(directory)
        prefixes.append(str(entry.parent) if entry.name in PREFIX_BIN_DIR_NAMES else str(entry))
    return list(dict.fromkeys(prefixes))


def _scan_libraries(
    image_path: Path,
    runtime: ContainerRuntime,
    path_dirs: list[str],
    failures: _ProbeFailures,
) -> list[LibraryPayload]:
    """Every R library and Python distribution installed inside `image_path`.

    The container half of `libraries.py`: the same layouts, rendered as two
    bounded in-image `find`s per prefix by the builders that live beside the
    layout constants, then one `cat` per metadata file — the same per-file
    cost profile as the man walk, absorbed after the first scan by the
    digest-skip. (Batching every `cat` into one delimited `sh` loop was
    measured at ~100× fewer execs and rejected: a metadata body containing
    the delimiter line would silently shift every following library's
    version onto the wrong name — the exact corruption class `libraries.py`
    exists to prevent.)

    TODO: revisit that rejection with a per-scan random nonce as the
    delimiter — unguessable by image content, which dissolves the corruption
    objection — and fold the two per-prefix finds into one. Its own PR: it
    changes the in-image protocol and deserves its own tests, and the cost
    it addresses is the one-off full rescan a CACHE_FORMAT bump forces.

    find lists in readdir order, so hits are sorted before reading: python
    by path for determinism alone, R by `_r_metadata_sort_key` so
    `site-library` precedes `library` — the copy `library(x)` actually
    loads — before first-seen-wins dedup turns order into the answer.
    """
    found: dict[tuple[str, str], LibraryPayload] = {}
    for prefix in _install_prefixes(path_dirs):
        for ecosystem, build_find_command, sort_key in _ECOSYSTEM_FINDS:
            metadata_files = sorted(
                _find_metadata_files(
                    image_path, runtime, prefix, build_find_command(prefix), failures
                ),
                key=sort_key,
            )
            if failures.listing_failed:
                # The most expensive place to carry on regardless: what is
                # left is the other ecosystem's find, every remaining
                # prefix's two, and one `cat` per distribution any of them
                # lists — all of it feeding a payload `_scan_image` will
                # discard for the last trusted scan.
                return []
            for file_path in metadata_files:
                text = _read_file_text(
                    image_path,
                    runtime,
                    file_path,
                    failures,
                    'could not read library metadata %s inside %s',
                )
                if text is None:
                    continue
                library = library_from_metadata_text(
                    text, ecosystem, source=f'{file_path} inside {image_path}'
                )
                if library is not None:
                    found.setdefault((library.ecosystem, library.name), library)
    return sorted(found.values(), key=lambda library: (library.ecosystem, library.name))


def _find_metadata_files(
    image_path: Path,
    runtime: ContainerRuntime,
    prefix: str,
    command: Sequence[str],
    failures: _ProbeFailures,
) -> list[str]:
    """The metadata paths `command` lists inside the image, or nothing.

    The command itself already skips *missing* directories (see
    `libraries.find_existing_start_points_command`); an error here means
    something that was there could not be read, or the exec — sh, find, the
    image — broke. Either marks the image's inventory untrustworthy, because
    what the find would have listed is unknown — so the cost is not this
    prefix's listing but the whole payload, which `_scan_image` then replaces
    with the last trusted scan, or refuses the root's snapshot over when
    there is none.
    """
    lines = _exec_lines(
        image_path,
        runtime,
        command,
        failures,
        'could not list libraries under %s inside %s',
        prefix,
        image_path,
    )
    return lines if lines is not None else []


def _r_metadata_sort_key(file_path: str) -> tuple[int, str]:
    """`site-library` hits before `library` hits, then by path.

    A plain path sort would invert R's precedence — `library` sorts before
    `site-library` lexically — and hand the dedup the bundled copy of a
    package that `library(x)` would actually load from `site-library`. The
    order itself comes from `libraries.r_library_rank`, beside the tuple the
    find's own start points are built from, so the two cannot disagree.
    """
    return (r_library_rank(file_path), file_path)


_FindCommandBuilder = Callable[[str], tuple[str, str, str]]
_MetadataSortKey = Callable[[str], tuple[int, str]]
_EcosystemFind = tuple[Ecosystem, _FindCommandBuilder, _MetadataSortKey | None]

#: One row per ecosystem — the find builder and the hit-ordering rule —
#: so `_scan_libraries` grows a third ecosystem by adding a row, not by
#: threading a fourth name through its nested loops. `None` sorts by path.
_ECOSYSTEM_FINDS: Final[tuple[_EcosystemFind, ...]] = (
    (ECOSYSTEM_R, r_metadata_find_command, _r_metadata_sort_key),
    (ECOSYSTEM_PYTHON, python_metadata_find_command, None),
)


def _exec_lines(
    image_path: Path,
    runtime: ContainerRuntime,
    command: Sequence[str],
    failures: _ProbeFailures,
    failure_message: str,
    *failure_args: object,
) -> list[str] | None:
    """`command`'s stdout as stripped, non-empty lines — or None on failure.

    Every in-image listing tokenises through here, so handling a new output
    shape (CRLF images, a move to `find -print0`) is one edit rather than
    one per listing, where a missed copy silently loses that listing's
    entries. Failure warns with `failure_message`, marks the image's
    inventory untrustworthy — which is what makes `_scan_image` fall back to
    the last trusted scan rather than upload a listing missing an unknown
    number of entries — and returns None so callers can still distinguish it
    from an empty listing.

    The error's own text is appended to that warning rather than dropped:
    the finds no longer send find's complaints to `/dev/null`, so this is
    the sentence naming *which* directory refused and why — the difference
    between a permission problem inside one image and an image with no
    `find` in it at all, which the message alone cannot tell apart.
    """
    try:
        listing = runtime.exec_capture(image_path, command)
    except ContainerExecutionError as error:
        logger.warning(f'{failure_message}: %s', *failure_args, error)
        failures.mark_untrustworthy_listing()
        return None
    return [line for line in (raw_line.strip() for raw_line in listing.splitlines()) if line]


def _read_file_text(
    image_path: Path,
    runtime: ContainerRuntime,
    file_path: str,
    failures: _ProbeFailures,
    failure_message: str,
) -> str | None:
    """One in-image file's text via `cat` — `zcat` for `.gz` — or None.

    Failure warns with `failure_message` (formatted with the file and image
    paths) and marks one item unreadable, *not* the listing untrustworthy:
    the listing named this file, so exactly one known thing is missing and
    the rest of the inventory stands. The image stays out of the scan cache,
    so the next scan re-reads it.

    The error's own text is appended, for the reason it is on a failed
    listing: a dangling symlink in `man1/`, a `.gz` that `zcat` rejects and a
    page the invoking uid may not open all produce the same sentence without
    it, and they call for three different remedies.
    """
    read_command = ('zcat', file_path) if file_path.endswith('.gz') else ('cat', file_path)
    try:
        return runtime.exec_capture(image_path, read_command)
    except ContainerExecutionError as error:
        logger.warning(f'{failure_message}: %s', file_path, image_path, error)
        failures.mark_unreadable_item()
        return None


def _compute_digest(image_path: Path) -> str:
    hasher = hashlib.sha256()
    with image_path.open('rb') as image_file:
        for chunk in iter(lambda: image_file.read(1024 * 1024), b''):
            hasher.update(chunk)
    return f'sha256:{hasher.hexdigest()}'


def _split_colon_path(raw_value: str) -> list[str]:
    stripped = raw_value.strip()
    return [entry for entry in stripped.split(':') if entry] if stripped else []


def _absolute_path_entries(
    raw_value: str, variable: str, image_path: Path, failures: _ProbeFailures
) -> list[str]:
    """One in-image path variable's entries, relative ones dropped with a warning.

    Filtering here rather than at each use is what protects everything
    downstream at once: both listing commands, and `_install_prefixes`, whose
    prefixes are these entries. Two reasons an entry has to be absolute:

    - **It would be a shell argument.** Every entry reaches an in-image
      `find` as a start point, and `shlex.quote` protects sh without
      protecting find — see `libraries.require_absolute_start_point`, which
      states the same rule where the command is built.
    - **It cannot mean anything.** `apptainer exec` runs with the *host's*
      working directory, so a relative entry resolves against the collector's
      cwd, not against anything inside the image — which is how a collector
      launched beside a `lib/python3.13/site-packages` tree came to catalogue
      the host's own distributions as the image's.

    A dropped entry marks the image degraded, on the *item* grade: exactly
    one named thing is missing from the inventory and everything else in it
    still stands, which is what `mark_unreadable_item` means even though
    nothing here was unreadable — the entry was refused rather than failed.
    Escalating to `mark_untrustworthy_listing` would be wrong, because
    nothing broke on our side and a relative entry is a defect in the image.
    But it must degrade *something*: an image whose entries are all relative
    produces an entirely blank payload, and a blank payload that is not
    degraded gets cached, so the digest-skip would replay it — a `.sif`'s
    bytes never change — and the version would stay empty in the catalogue
    forever. That is the permanent blank this whole rule exists to prevent,
    reachable by anyone who can drop an image on a scanned root.

    NOTE: the dropped entry is absent from the recorded `env` too, so the
    environment panel shows the image's PATH minus anything unresolvable.
    Reporting an entry the scan deliberately refused to follow would be the
    worse of the two, and there is nowhere on that panel to say why.
    """
    entries = []
    for entry in _split_colon_path(raw_value):
        if not PurePosixPath(entry).is_absolute():
            logger.warning(
                'ignoring relative %s entry %r inside %s: it names nothing in the image',
                variable,
                entry,
                image_path,
            )
            failures.mark_unreadable_item()
            continue
        entries.append(entry)
    return entries


def executables_find_command(directory: str) -> tuple[str, str, str]:
    """The in-image `find` that lists one PATH directory's executables.

    Flat (`-maxdepth 1`), because that is what PATH means. A directory
    missing from the image is skipped rather than listed, for the same
    reason the library finds skip theirs and more often: `/usr/local/sbin`
    is on almost every image's PATH and exists on few of them, so a listing
    that treated its absence as an error called most healthy images degraded.
    Quoting and the absolute-path guard are the shared builder's — the
    directory is the image's own PATH entry, which is image-controlled data
    reaching a shell.
    """
    return find_existing_start_points_command([directory], '-maxdepth 1 -type f -executable')


def manpages_find_command(directory: str) -> tuple[str, str, str]:
    """The in-image `find` that lists every file under one MANPATH directory.

    Recursive, unlike `executables_find_command`: man pages live in `man*`
    section directories below the MANPATH entry. Same quoting, absoluteness
    and missing-directory rules — and, being recursive, the listing with the
    most to lose to a directory it cannot read partway down, which is why
    that case fails loudly instead of returning what it managed to reach.
    """
    return find_existing_start_points_command([directory], '-type f')


def _list_executables(
    image_path: Path, runtime: ContainerRuntime, directory: str, failures: _ProbeFailures
) -> list[BinaryPayload]:
    lines = _exec_lines(
        image_path,
        runtime,
        executables_find_command(directory),
        failures,
        'could not list %s inside %s',
        directory,
        image_path,
    )
    return [BinaryPayload(name=Path(line).name, path=line) for line in lines or []]


def _read_manpages(
    image_path: Path, runtime: ContainerRuntime, directory: str, failures: _ProbeFailures
) -> list[ManPagePayload]:
    lines = _exec_lines(
        image_path,
        runtime,
        manpages_find_command(directory),
        failures,
        'could not list man pages under %s inside %s',
        directory,
        image_path,
    )

    manpages = []
    for file_path in lines or []:
        if not Path(file_path).parent.name.startswith('man'):
            continue

        parsed_name = parse_manpage_filename(Path(file_path).name)
        if parsed_name is None:
            logger.warning('unparseable man page filename inside %s: %s', image_path, file_path)
            continue
        name, section = parsed_name

        roff = _read_file_text(
            image_path, runtime, file_path, failures, 'could not read man page %s inside %s'
        )
        if roff is None:
            continue
        manpages.append(ManPagePayload(name=name, section=section, roff=roff))
    return manpages
