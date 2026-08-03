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
`$PATH`, `$MANPATH`, directory listings and man page text all live *inside*
the image, so every one of those goes through the injected `ContainerRuntime`
rather than a filesystem call. That is what lets this module's tests run
without apptainer installed: they pass a `FakeContainerRuntime` instead.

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
from collections.abc import Mapping
from pathlib import Path
from typing import Final

from ilifu_collector.manpage_naming import parse_manpage_filename
from ilifu_collector.runtime import ContainerExecutionError, ContainerRuntime
from ilifu_collector.walking import sorted_descendant_files
from ilifu_contracts.snapshot import BinaryPayload, ManPagePayload, PackagePayload, VersionPayload

logger = logging.getLogger(__name__)

_PATH_COMMAND = ('sh', '-c', 'echo $PATH')
_MANPATH_COMMAND = ('sh', '-c', 'echo $MANPATH')
_IMAGE_NAME_PATTERN = '*.sif'


class ContainerRootNotFoundError(Exception):
    """Raised when a configured container root does not exist on disk."""


def scan_container_root(
    root: Path,
    runtime: ContainerRuntime,
    previous_versions: Mapping[str, VersionPayload] | None = None,
) -> list[PackagePayload]:
    """Scan every `*.sif` image under `root`, at any depth, into packages.

    Naming, symlink and collision rules are the module docstring's.
    `previous_versions` maps an image's path (as `str`) to the `VersionPayload`
    produced for it on a prior scan; an image whose digest still matches is
    reused unchanged rather than re-entered via `runtime`.
    """
    if not root.is_dir():
        raise ContainerRootNotFoundError(f'container root does not exist: {root}')

    known_versions = previous_versions or {}
    packages = []
    for name, discovered in sorted(_discover_images(root).items()):
        versions = []
        for _, image_path in sorted(discovered.items()):
            # One unreadable image costs itself, never the root's scan —
            # with no digest there is nothing truthful to record, so it is
            # skipped rather than invented. (An image whose *probes* fail is
            # different: it has a digest, and `_scan_image` records it with
            # empty listings rather than dropping it, because under
            # full-snapshot semantics absence means removal.)
            try:
                versions.append(
                    _scan_image(image_path, runtime, known_versions.get(str(image_path)))
                )
            except OSError as error:
                logger.warning('could not read container image %s: %s', image_path, error)
        if versions:
            packages.append(PackagePayload(name=name, versions=versions))
    return packages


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
            logger.warning('could not read container image %s: %s', image_path, error)
            continue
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


#: Squashfs ('hsqs' at offset 0) and a raw ext2/3 filesystem (0xEF53 at
#: superblock offset 1080) — the two shapes legacy Singularity images take.
#: A blocklist of formats known to trigger apptainer's convert-to-sandbox
#: path, deliberately not an allowlist requiring SIF magic: an unrecognised
#: file fails its probes fast and is recorded with empty listings, which is
#: honest, while conversion burns minutes of CPU per exec and needs /tmp.
_SQUASHFS_MAGIC: Final = b'hsqs'
_EXT_SUPERBLOCK_MAGIC_OFFSET: Final = 1080
_EXT_SUPERBLOCK_MAGIC: Final = b'\x53\xef'
_SNIFF_LENGTH: Final = _EXT_SUPERBLOCK_MAGIC_OFFSET + len(_EXT_SUPERBLOCK_MAGIC)


def _is_legacy_image_format(image_path: Path) -> bool:
    """Whether `image_path` is a pre-SIF Singularity image, whatever its name.

    Sniffed by content because the production case is exactly a legacy image
    *renamed* `.sif`. Raises `OSError` (handled by the caller's skip) rather
    than guessing when the file cannot be read.
    """
    with image_path.open('rb') as image_file:
        head = image_file.read(_SNIFF_LENGTH)
    if head[: len(_SQUASHFS_MAGIC)] == _SQUASHFS_MAGIC:
        return True
    return head[_EXT_SUPERBLOCK_MAGIC_OFFSET:_SNIFF_LENGTH] == _EXT_SUPERBLOCK_MAGIC


def _scan_image(
    image_path: Path, runtime: ContainerRuntime, previous_version: VersionPayload | None
) -> VersionPayload:
    digest = _compute_digest(image_path)
    if previous_version is not None and previous_version.image_digest == digest:
        return previous_version

    try:
        path_dirs = _split_colon_path(runtime.exec_capture(image_path, _PATH_COMMAND))
        manpath_dirs = _split_colon_path(runtime.exec_capture(image_path, _MANPATH_COMMAND))
    except ContainerExecutionError as error:
        # The image exists and has a digest; what is unavailable is its
        # contents. Recorded with empty listings rather than dropped: under
        # full-snapshot semantics an omitted image is a *removal*, and a
        # transiently broken one must not flap in and out of the catalogue.
        # This is also what keeps one FATAL-ing image from killing the whole
        # root's scan with exit 1, which it did in production.
        logger.warning('could not probe %s for PATH/MANPATH: %s', image_path, error)
        return VersionPayload(
            version=image_path.stem, image_path=str(image_path), image_digest=digest, env={}
        )

    env: dict[str, list[str]] = {}
    if path_dirs:
        env['PATH'] = path_dirs
    if manpath_dirs:
        env['MANPATH'] = manpath_dirs

    binaries = [
        binary
        for directory in path_dirs
        for binary in _list_executables(image_path, runtime, directory)
    ]
    manpages = [
        manpage
        for directory in manpath_dirs
        for manpage in _read_manpages(image_path, runtime, directory)
    ]

    return VersionPayload(
        version=image_path.stem,
        image_path=str(image_path),
        image_digest=digest,
        env=env,
        binaries=binaries,
        manpages=manpages,
    )


def _compute_digest(image_path: Path) -> str:
    hasher = hashlib.sha256()
    with image_path.open('rb') as image_file:
        for chunk in iter(lambda: image_file.read(1024 * 1024), b''):
            hasher.update(chunk)
    return f'sha256:{hasher.hexdigest()}'


def _split_colon_path(raw_value: str) -> list[str]:
    stripped = raw_value.strip()
    return [entry for entry in stripped.split(':') if entry] if stripped else []


def _list_executables(
    image_path: Path, runtime: ContainerRuntime, directory: str
) -> list[BinaryPayload]:
    try:
        listing = runtime.exec_capture(
            image_path, ('find', directory, '-maxdepth', '1', '-type', 'f', '-executable')
        )
    except ContainerExecutionError:
        logger.warning('could not list %s inside %s', directory, image_path)
        return []

    return [
        BinaryPayload(name=Path(line).name, path=line)
        for line in (raw_line.strip() for raw_line in listing.splitlines())
        if line
    ]


def _read_manpages(
    image_path: Path, runtime: ContainerRuntime, directory: str
) -> list[ManPagePayload]:
    try:
        listing = runtime.exec_capture(image_path, ('find', directory, '-type', 'f'))
    except ContainerExecutionError:
        logger.warning('could not list man pages under %s inside %s', directory, image_path)
        return []

    manpages = []
    for raw_line in listing.splitlines():
        file_path = raw_line.strip()
        if not file_path or not Path(file_path).parent.name.startswith('man'):
            continue

        parsed_name = parse_manpage_filename(Path(file_path).name)
        if parsed_name is None:
            logger.warning('unparseable man page filename inside %s: %s', image_path, file_path)
            continue
        name, section = parsed_name

        roff = _read_manpage_text(image_path, runtime, file_path)
        if roff is None:
            continue
        manpages.append(ManPagePayload(name=name, section=section, roff=roff))
    return manpages


def _read_manpage_text(image_path: Path, runtime: ContainerRuntime, file_path: str) -> str | None:
    read_command = ('zcat', file_path) if file_path.endswith('.gz') else ('cat', file_path)
    try:
        return runtime.exec_capture(image_path, read_command)
    except ContainerExecutionError:
        logger.warning('could not read man page %s inside %s', file_path, image_path)
        return None
