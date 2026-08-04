"""Every apptainer invocation the collector makes, behind one narrow seam.

`containers.py` needs to run commands *inside* a `.sif` image (read `$PATH`,
list directories, cat man pages) without ever knowing whether that happens
via a real `apptainer exec` subprocess or a canned response. `ContainerRuntime`
is that seam: `containers.py` is written entirely against the protocol, so its
tests can run in plain CI containers where apptainer is not installed, while
`ApptainerRuntime` is exercised separately with `subprocess.run` stubbed out.
"""

from __future__ import annotations

import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Final, Protocol


class ContainerExecutionError(Exception):
    """Raised when a command executed inside a container image fails."""


class ApptainerNotAvailableError(Exception):
    """Raised when the `apptainer` binary itself cannot be run at all.

    The boundary is what the failure says about the *binary*, not about one
    exec: only "not on PATH" and "not executable" belong here, because they
    are true of every command that will ever be attempted. A spawn that fails
    for a reason describing the node instead — no memory or descriptors left
    for a fork — is a `ContainerExecutionError`, so it costs one image its
    listing rather than the whole run.

    Deliberately neither a `ContainerExecutionError` nor an `OSError`: the
    first is "this image lost its own listing, carry on", and `containers.py`
    treats the second as "this image file is unreadable, skip it" — both
    per-image degradations. A runtime that cannot exec *anything* has to
    abort the scan loudly instead, the way `LmodNotAvailableError` does for
    module roots, or a node missing apptainer uploads an empty snapshot and
    reports success.
    """


#: How long one `apptainer exec` may take before it is abandoned. Chosen as
#: the tighter of the two candidates offered against real ilifu usage: a
#: pathological root with many hung images wastes at most a minute per
#: command, and a legitimately cold multi-GB .sif on shared storage that
#: needs longer is what `--exec-timeout` exists for — an operator decision,
#: not a release.
DEFAULT_EXEC_TIMEOUT_SECONDS: float = 60.0

#: The key `FakeContainerRuntime` looks `inspect_deffile` responses up under,
#: in the same `(image path, command tuple)` map `exec_capture` uses. A
#: pseudo-command, not a real one: no shell inside the image ever runs
#: `inspect --deffile` — the real runtime passes it to apptainer itself.
DEFFILE_COMMAND: Final[tuple[str, str]] = ('inspect', '--deffile')


def require_apptainer() -> None:
    """Raise `ApptainerNotAvailableError` unless apptainer is runnable here.

    The up-front form of the check `exec_capture` performs implicitly, for
    the same reason `watch` checks lmod before starting its observer: the
    watch loop deliberately survives rescan failures, so a missing binary
    found *there* is a daemon logging the same failure forever rather than
    a sentence at start-up.

    Named for what it does, and returning nothing, because the resolved path
    was a promise this could not keep: `exec_capture` spawns the bare name
    `apptainer` and lets the OS resolve it again, so on a node with two
    installs, or with `PATH` changed between this check and the first exec,
    the binary that was validated need not be the one that runs. Returning
    the path invited a reader to assume otherwise; neither caller ever used
    it. (`find_lmod` genuinely returns a location its callers need, which is
    why it keeps its shape.)
    """
    if shutil.which('apptainer') is None:
        raise ApptainerNotAvailableError(
            'apptainer was not found on PATH; run the collector on a node with apptainer installed'
        )


class ContainerRuntime(Protocol):
    """Anything that can run a command inside a `.sif` image and read its def file."""

    def exec_capture(self, image_path: Path, command: Sequence[str]) -> str:
        """Run `command` inside `image_path`; return its captured, decoded stdout."""
        ...

    def inspect_deffile(self, image_path: Path) -> str:
        """The image's definition file, or '' when it records none.

        A second primitive rather than a command passed to `exec_capture`,
        because it is not an exec *inside* the image: `apptainer inspect
        --deffile` reads the SIF's own deffile descriptor, and only falls back
        to entering the image (`apptainer exec --contain …` under the hood)
        when the image carries no `inspect-metadata.json` descriptor.
        Modelling it as an exec would put a command in the fake's map that no
        shell ever runs.
        """
        ...


class ApptainerRuntime:
    """Real `ContainerRuntime`, backed by the `apptainer` binary via subprocess.

    # NOTE: the design handoff's prose says `singularity exec`; this
    # milestone's architecture note is explicit that the login node has
    # `apptainer` (the current name for the same tool family), so that is
    # what this collector shells out to.
    """

    def __init__(self, timeout_seconds: float = DEFAULT_EXEC_TIMEOUT_SECONDS) -> None:
        self.timeout_seconds = timeout_seconds

    def exec_capture(self, image_path: Path, command: Sequence[str]) -> str:
        return self._run(
            ['apptainer', 'exec', str(image_path), *command],
            f'apptainer exec {image_path} {list(command)!r}',
        )

    def inspect_deffile(self, image_path: Path) -> str:
        # Empty stdout with exit 0 is the *answer* "this image records no
        # definition file", not a failure: apptainer prints the def file only
        # when it found one, and both of its lookups (the SIF deffile
        # descriptor, then `/.singularity.d/Singularity` inside the image)
        # are guarded. Any real failure exits non-zero and lands in `_run`'s
        # non-zero branch.
        return self._run(
            ['apptainer', 'inspect', '--deffile', str(image_path)],
            f'apptainer inspect --deffile {image_path}',
        )

    def _run(self, argv: list[str], description: str) -> str:
        # A timeout, so a single hung or pathological image cannot block the
        # collector indefinitely and stop `watch` from ever scanning again.
        # `TimeoutExpired` becomes the same `ContainerExecutionError` every
        # caller already logs and skips on: the image loses its own listing,
        # the scan carries on.
        # `encoding=` and `errors=` are not optional (the same rule as
        # `libraries._read_metadata_headers`): without them the codec is
        # strict and locale-dependent, and one latin-1 byte in a `cat`-ed
        # DESCRIPTION raises `UnicodeDecodeError` — a `ValueError` no caller
        # catches, so a single accented author name inside one image would
        # abort the whole root's scan.
        try:
            completed = subprocess.run(
                argv,
                capture_output=True,
                encoding='utf-8',
                errors='replace',
                check=False,
                timeout=self.timeout_seconds,
            )
        except subprocess.TimeoutExpired as error:
            raise ContainerExecutionError(
                f'{description} timed out after {self.timeout_seconds}s'
            ) from error
        except (FileNotFoundError, PermissionError) as error:
            # The binary itself cannot be run — missing from PATH, or not
            # executable. Nothing about the image can be concluded from that,
            # and every later exec would fail identically, so abort loudly.
            # Listed before the bare `OSError` below because both are its
            # subclasses and the first matching clause wins.
            raise ApptainerNotAvailableError(f'cannot run apptainer: {error}') from error
        except OSError as error:
            # NOTE: any other spawn failure describes the *node*, not the
            # binary — EAGAIN/ENOMEM out of fork() under memory pressure,
            # EMFILE from a full descriptor table. One image's scan spawns an
            # exec per PATH directory, per prefix find and per metadata file,
            # so on a busy login node one of those can be refused at random;
            # calling that "apptainer is not installed" would throw away an
            # almost-complete scan over a misconfiguration that does not
            # exist. Degrade this one command instead, the way a nonzero exit
            # already does: the caller in `containers.py` marks the payload
            # degraded, which also keeps it out of the digest cache so the
            # next scan re-probes.
            raise ContainerExecutionError(f'{description} could not be started: {error}') from error
        if completed.returncode != 0:
            raise ContainerExecutionError(
                f'{description} failed (exit {completed.returncode}): {completed.stderr.strip()}'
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

    def inspect_deffile(self, image_path: Path) -> str:
        """The mapped definition file, or '' — the answer, not a failure.

        Unlike `exec_capture`, an unmapped image does not raise here: real
        apptainer answers exit 0 with empty stdout for an image built without
        a def file, so '' is a healthy image's reply — and the default every
        response map written before def files were collected should get,
        rather than every such test suddenly exercising the failure path. The
        failure path is reachable through a purpose-built double
        (`_FailingInspectRuntime` in `tests/test_containers.py`), the same way
        `_RecordingRuntime` already extends this class for what it cannot say.
        """
        return self._responses.get((str(image_path), DEFFILE_COMMAND), '')
