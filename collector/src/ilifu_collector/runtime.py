"""Every apptainer invocation the collector makes, behind one narrow seam.

`containers.py` needs to run commands *inside* a `.sif` image (read `$PATH`,
list directories, cat man pages) without ever knowing whether that happens
via a real `apptainer exec` subprocess or a canned response. `ContainerRuntime`
is that seam: `containers.py` is written entirely against the protocol, so its
tests can run in plain CI containers where apptainer is not installed, while
`ApptainerRuntime` is exercised separately with `subprocess.run` stubbed out.
"""

from __future__ import annotations

import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Protocol


class ContainerExecutionError(Exception):
    """Raised when a command executed inside a container image fails."""


class ContainerRuntime(Protocol):
    """Anything that can run a command inside a `.sif` image and capture stdout."""

    def exec_capture(self, image_path: Path, command: Sequence[str]) -> str:
        """Run `command` inside `image_path`; return its captured, decoded stdout."""
        ...


class ApptainerRuntime:
    """Real `ContainerRuntime`, backed by the `apptainer` binary via subprocess.

    # NOTE: the design handoff's prose says `singularity exec`; this
    # milestone's architecture note is explicit that the login node has
    # `apptainer` (the current name for the same tool family), so that is
    # what this collector shells out to.
    """

    def exec_capture(self, image_path: Path, command: Sequence[str]) -> str:
        # TODO: pass a timeout. Without one a single hung or pathological image
        # blocks the collector indefinitely, and `watch` never scans again.
        # Needs a sensible value chosen against real ilifu images rather than
        # guessed, since a cold .sif on shared storage can legitimately take a
        # while to start.
        completed = subprocess.run(
            ['apptainer', 'exec', str(image_path), *command],
            capture_output=True,
            text=True,
            check=False,
        )
        if completed.returncode != 0:
            raise ContainerExecutionError(
                f'apptainer exec {image_path} {list(command)!r} failed '
                f'(exit {completed.returncode}): {completed.stderr.strip()}'
            )
        return completed.stdout


class FakeContainerRuntime:
    """In-memory `ContainerRuntime` double: no apptainer binary required.

    Configured with a mapping from `(image path, command tuple)` to canned
    stdout, so `containers.py`'s tests exercise its real directory-walking and
    man-page-reading logic while never shelling out. A command absent from
    `responses` raises `ContainerExecutionError`, the same failure shape as a
    real nonzero-exit `apptainer` invocation — so `containers.py`'s
    error-handling paths (an unreadable directory, a missing man page) are
    reachable without needing a real broken image.
    """

    def __init__(self, responses: dict[tuple[str, tuple[str, ...]], str]) -> None:
        self._responses = responses

    def exec_capture(self, image_path: Path, command: Sequence[str]) -> str:
        key = (str(image_path), tuple(command))
        try:
            return self._responses[key]
        except KeyError:
            raise ContainerExecutionError(
                f'no fake response configured for {image_path} {tuple(command)!r}'
            ) from None
