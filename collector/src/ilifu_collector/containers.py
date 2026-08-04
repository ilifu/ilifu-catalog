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
import shlex
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Final

from ilifu_collector.libraries import (
    ECOSYSTEM_PYTHON,
    ECOSYSTEM_R,
    PREFIX_BIN_DIR_NAMES,
    Ecosystem,
    library_from_metadata_text,
    python_metadata_find_command,
    r_metadata_find_command,
    tolerant_find_command,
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


class _ProbeFailures:
    """Whether any in-image probe failed while building one image's payload."""

    def __init__(self) -> None:
        self.degraded = False

    def mark(self) -> None:
        self.degraded = True


@dataclass(frozen=True)
class ContainerScanResult:
    """A root's scanned packages, plus which images scanned incompletely.

    `packages` is what gets *uploaded* — degraded payloads included, because
    under full-snapshot semantics an omitted image is a removal, and a
    transiently broken image must not flap out of the catalogue.
    """

    packages: list[PackagePayload]
    degraded_image_paths: frozenset[str]

    def cacheable_packages(self) -> list[PackagePayload]:
        """`packages` minus every degraded version: what `save_scan` may keep.

        A degraded payload carries the image's real digest next to listings
        that reflect a failure, not the image — and a `.sif`'s bytes never
        change, so a cached copy would satisfy the digest-skip on every later
        scan and the image would stay blank in the catalogue forever.
        Excluding it makes the next scan re-probe: a transient failure heals
        on its own, and a persistent one warns on every scan instead of
        exactly once.
        """
        if not self.degraded_image_paths:
            return self.packages
        cacheable = []
        for package in self.packages:
            versions = [
                version
                for version in package.versions
                if version.image_path not in self.degraded_image_paths
            ]
            if versions:
                cacheable.append(package.model_copy(update={'versions': versions}))
        return cacheable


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
    payloads were built with a failed probe are named in the result's
    `degraded_image_paths` — see `ContainerScanResult.cacheable_packages`.
    """
    if not root.is_dir():
        raise ContainerRootNotFoundError(f'container root does not exist: {root}')

    known_versions = previous_versions or {}
    packages = []
    degraded_image_paths: set[str] = set()
    for name, discovered in sorted(_discover_images(root).items()):
        versions = []
        for _, image_path in sorted(discovered.items()):
            previous_version = known_versions.get(str(image_path))
            # One unreadable image costs itself, never the root's scan. With
            # a cached payload, its last uploaded state is reused: a transient
            # read blip (EIO, a stale NFS handle mid-hash) must not become a
            # catalogue *removal* under full-snapshot semantics. With no
            # cached payload there is nothing truthful to record, so it is
            # skipped rather than invented. (An image whose *probes* fail is
            # different: it has a digest, and `_scan_image` records it with
            # empty listings rather than dropping it.)
            try:
                digest = _compute_digest(image_path)
            except OSError as error:
                if previous_version is None:
                    logger.warning('could not read container image %s: %s', image_path, error)
                else:
                    logger.warning(
                        'could not read container image %s (%s); reusing its last uploaded scan',
                        image_path,
                        error,
                    )
                    versions.append(previous_version)
                continue
            failures = _ProbeFailures()
            versions.append(_scan_image(image_path, runtime, digest, previous_version, failures))
            if failures.degraded:
                degraded_image_paths.add(str(image_path))
        if versions:
            packages.append(PackagePayload(name=name, versions=versions))
    return ContainerScanResult(
        packages=packages, degraded_image_paths=frozenset(degraded_image_paths)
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
            # cached payload, or skip with a warning when there is none.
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


#: Squashfs ('hsqs' at offset 0) and a raw ext2/3 filesystem (0xEF53 at
#: superblock offset 1080) — the two shapes legacy Singularity images take.
#: A blocklist of formats known to trigger apptainer's convert-to-sandbox
#: path, deliberately not an allowlist requiring SIF magic: an unrecognised
#: file fails its probes fast and is recorded with empty listings, which is
#: honest, while conversion burns minutes of CPU per exec and needs /tmp.
#: The SIF magic *is* still checked, but in the other direction — a file
#: that carries it is a SIF regardless of what its descriptor region holds
#: at offset 1080, where UUIDs and free-form descriptor names can collide
#: with the two ext bytes on a valid image.
_SIF_MAGIC_OFFSET: Final = 32
_SIF_MAGIC: Final = b'SIF_MAGIC'
_SQUASHFS_MAGIC: Final = b'hsqs'
_EXT_SUPERBLOCK_MAGIC_OFFSET: Final = 1080
_EXT_SUPERBLOCK_MAGIC: Final = b'\x53\xef'
_SNIFF_LENGTH: Final = _EXT_SUPERBLOCK_MAGIC_OFFSET + len(_EXT_SUPERBLOCK_MAGIC)


def _is_legacy_image_format(image_path: Path) -> bool:
    """Whether `image_path` is a pre-SIF Singularity image, whatever its name.

    Sniffed by content because the production case is exactly a legacy image
    *renamed* `.sif`. Raises `OSError` rather than guessing when the file
    cannot be read; the caller warns, assumes SIF, and leaves the unreadable
    file to the digest read's one rule — reuse the cached payload, or skip.
    """
    with image_path.open('rb') as image_file:
        head = image_file.read(_SNIFF_LENGTH)
    if head[_SIF_MAGIC_OFFSET : _SIF_MAGIC_OFFSET + len(_SIF_MAGIC)] == _SIF_MAGIC:
        return False
    if head[: len(_SQUASHFS_MAGIC)] == _SQUASHFS_MAGIC:
        return True
    return head[_EXT_SUPERBLOCK_MAGIC_OFFSET:_SNIFF_LENGTH] == _EXT_SUPERBLOCK_MAGIC


def _scan_image(
    image_path: Path,
    runtime: ContainerRuntime,
    digest: str,
    previous_version: VersionPayload | None,
    failures: _ProbeFailures,
) -> VersionPayload:
    if previous_version is not None and previous_version.image_digest == digest:
        return previous_version

    try:
        path_dirs = _split_colon_path(runtime.exec_capture(image_path, _PATH_COMMAND))
    except ContainerExecutionError as error:
        # The image exists and has a digest; what is unavailable is its
        # contents. Recorded with empty listings rather than dropped: under
        # full-snapshot semantics an omitted image is a *removal*, and a
        # transiently broken one must not flap in and out of the catalogue.
        # This is also what keeps one FATAL-ing image from killing the whole
        # root's scan with exit 1, which it did in production.
        logger.warning('could not probe %s for PATH: %s', image_path, error)
        failures.mark()
        return VersionPayload(
            version=image_path.stem, image_path=str(image_path), image_digest=digest, env={}
        )

    try:
        manpath_dirs = _split_colon_path(runtime.exec_capture(image_path, _MANPATH_COMMAND))
    except ContainerExecutionError as error:
        # Probed separately from PATH on purpose: the PATH answer is already
        # in hand, and one flaky exec must cost the man pages alone, not the
        # binaries and libraries with them.
        logger.warning('could not probe %s for MANPATH: %s', image_path, error)
        failures.mark()
        manpath_dirs = []

    env: dict[str, list[str]] = {}
    if path_dirs:
        env['PATH'] = path_dirs
    if manpath_dirs:
        env['MANPATH'] = manpath_dirs

    binaries = [
        binary
        for directory in path_dirs
        for binary in _list_executables(image_path, runtime, directory, failures)
    ]
    manpages = [
        manpage
        for directory in manpath_dirs
        for manpage in _read_manpages(image_path, runtime, directory, failures)
    ]

    return VersionPayload(
        version=image_path.stem,
        image_path=str(image_path),
        image_digest=digest,
        env=env,
        binaries=binaries,
        manpages=manpages,
        libraries=_scan_libraries(image_path, runtime, path_dirs, failures),
    )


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

    The command itself already hides *missing* directories (`2>/dev/null`
    with find's partial-error exit tolerated); an error here means the exec
    — sh, find, the image — broke, and costs this prefix's listing with a
    warning, not the scan.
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
    package that `library(x)` would actually load from `site-library`.
    """
    return (0 if '/site-library/' in file_path else 1, file_path)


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
    entries. Failure warns with `failure_message`, marks the payload
    degraded, and returns None so callers can distinguish it from an empty
    listing.
    """
    try:
        listing = runtime.exec_capture(image_path, command)
    except ContainerExecutionError:
        logger.warning(failure_message, *failure_args)
        failures.mark()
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
    paths) and marks the payload degraded: the next scan re-reads.
    """
    read_command = ('zcat', file_path) if file_path.endswith('.gz') else ('cat', file_path)
    try:
        return runtime.exec_capture(image_path, read_command)
    except ContainerExecutionError:
        logger.warning(failure_message, file_path, image_path)
        failures.mark()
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


def executables_find_command(directory: str) -> tuple[str, str, str]:
    """The in-image `find` that lists one PATH directory's executables.

    Flat (`-maxdepth 1`), because that is what PATH means. Tolerant of a
    missing directory for the same reason the library finds are, and more
    often: `/usr/local/sbin` is on almost every image's PATH and exists on
    few of them, so an intolerant listing called most healthy images
    degraded. `shlex.quote` because the directory is the image's own PATH
    entry — image-controlled data reaching a shell.
    """
    return tolerant_find_command(f'{shlex.quote(directory)} -maxdepth 1 -type f -executable')


def manpages_find_command(directory: str) -> tuple[str, str, str]:
    """The in-image `find` that lists every file under one MANPATH directory.

    Recursive, unlike `executables_find_command`: man pages live in `man*`
    section directories below the MANPATH entry. Same quoting and
    missing-directory rules.
    """
    return tolerant_find_command(f'{shlex.quote(directory)} -type f')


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
