"""Scan a container root into snapshot payloads.

Layout convention: `<root>/<name>/<version>.sif`, mirroring `modules.py`'s
`<root>/<name>/<version>.lua`. Unlike modules, nothing here is readable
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

from ilifu_collector.manpage_naming import parse_manpage_filename
from ilifu_collector.runtime import ContainerExecutionError, ContainerRuntime
from ilifu_contracts.snapshot import BinaryPayload, ManPagePayload, PackagePayload, VersionPayload

logger = logging.getLogger(__name__)

_PATH_COMMAND = ('sh', '-c', 'echo $PATH')
_MANPATH_COMMAND = ('sh', '-c', 'echo $MANPATH')


class ContainerRootNotFoundError(Exception):
    """Raised when a configured container root does not exist on disk."""


def scan_container_root(
    root: Path,
    runtime: ContainerRuntime,
    previous_versions: Mapping[str, VersionPayload] | None = None,
) -> list[PackagePayload]:
    """Scan every `<root>/<name>/<version>.sif` image into packages.

    `previous_versions` maps an image's path (as `str`) to the `VersionPayload`
    produced for it on a prior scan; an image whose digest still matches is
    reused unchanged rather than re-entered via `runtime`.
    """
    if not root.is_dir():
        raise ContainerRootNotFoundError(f'container root does not exist: {root}')

    known_versions = previous_versions or {}
    packages = []
    for package_dir in sorted(entry for entry in root.iterdir() if entry.is_dir()):
        versions = [
            _scan_image(image_path, runtime, known_versions.get(str(image_path)))
            for image_path in sorted(package_dir.glob('*.sif'))
        ]
        if versions:
            packages.append(PackagePayload(name=package_dir.name, versions=versions))
    return packages


def _scan_image(
    image_path: Path, runtime: ContainerRuntime, previous_version: VersionPayload | None
) -> VersionPayload:
    digest = _compute_digest(image_path)
    if previous_version is not None and previous_version.image_digest == digest:
        return previous_version

    path_dirs = _split_colon_path(runtime.exec_capture(image_path, _PATH_COMMAND))
    manpath_dirs = _split_colon_path(runtime.exec_capture(image_path, _MANPATH_COMMAND))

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
