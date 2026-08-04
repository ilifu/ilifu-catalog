"""Collector CLI: `scan` for one pass, `watch` to rescan a root on change.

Both commands funnel through `run_scan`, which is dependency-injected (a
clock, a `ContainerRuntime`, a client factory) so tests exercise the wiring
without a real network call, a real apptainer binary, or a real clock.
`watch` layers a debounced filesystem watcher on top: a burst of events
(a rescan mid-rsync, dozens of module files landing at once) collapses into
one rescan once the root goes quiet for `--debounce-seconds`.
"""

from __future__ import annotations

import datetime as dt
import logging
import time
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Literal, cast

import typer
from watchdog.events import FileSystemEvent, FileSystemEventHandler
from watchdog.observers import Observer

from ilifu_collector import __version__
from ilifu_collector.client import (
    DEFAULT_BATCH_SIZE,
    SnapshotClient,
    SnapshotUploadError,
    require_a_safe_base_url,
)
from ilifu_collector.containers import (
    ContainerScanResult,
    UntrustworthyImageScanError,
    scan_container_root,
)
from ilifu_collector.lmod import (
    LmodNotAvailableError,
    LmodRuntime,
    RealLmodRuntime,
    find_lmod,
)
from ilifu_collector.modules import scan_module_root
from ilifu_collector.runtime import (
    DEFAULT_EXEC_TIMEOUT_SECONDS,
    ApptainerNotAvailableError,
    ApptainerRuntime,
    ContainerRuntime,
    require_apptainer,
)
from ilifu_collector.snapshot_cache import load_previous_versions, save_scan
from ilifu_contracts.snapshot import SnapshotAccepted, SnapshotOpen

logger = logging.getLogger(__name__)

app = typer.Typer(
    help='Scan ilifu module/container roots and upload the result to the catalog API.'
)

SnapshotKind = Literal['module', 'container']
_VALID_KINDS = ('module', 'container')


def _validate_kind(kind: str) -> SnapshotKind:
    """Narrow a CLI-supplied `kind` string to the `SnapshotKind` literal, or raise."""
    if kind not in _VALID_KINDS:
        raise typer.BadParameter(f'kind must be one of {_VALID_KINDS}, got {kind!r}')
    return cast(SnapshotKind, kind)


def _require_tool_for(snapshot_kind: SnapshotKind) -> None:
    """Check the tool this kind of scan needs, before anything is scanned.

    One encoding of the rule, used by both commands. Written twice it drifted
    immediately — `watch` dispatched on kind while `scan` checked apptainer
    inline and left lmod to be discovered by the module scanner's first call —
    and a third kind in `_VALID_KINDS` would have been added to whichever
    site the author happened to be reading.

    Up front rather than at first use, because a scan can reach the upload
    without ever invoking the tool: every image skipped at discovery, or every
    digest matching a warm cache. Left that late, a run on a node without the
    tool prints an acceptance and exits 0, having uploaded a snapshot whose
    emptiness means "remove everything" and whose refusal happens in a
    background apply this collector never sees. `watch` needs it earlier
    still: `_watch_loop` deliberately swallows a *rescan*'s failures, so a
    missing binary found there is a daemon logging the same thing forever.
    """
    tool_check = find_lmod if snapshot_kind == 'module' else require_apptainer
    try:
        tool_check()
    except (LmodNotAvailableError, ApptainerNotAvailableError) as error:
        # Surfaced as a CLI error rather than a traceback: both are the
        # failure someone meets when they run the collector on the wrong
        # machine, and the fix (run it on a node that has the tool) is a
        # sentence.
        raise typer.BadParameter(str(error)) from error


def _validate_api_base_url(api_base_url: str) -> str:
    """Reject an unusable `--api-base-url` before anything is scanned.

    `SnapshotClient` refuses a plaintext URL on its own, but it is constructed
    *after* the scan finishes — so without this the operator waits out a full
    scan of the cluster, minutes of `module show` and man-page walking, only
    to be told the URL was wrong from the start. Checked here alongside
    `--kind`, both arguments answered in the same second.

    Reported as `BadParameter` so it reads as the argument mistake it is,
    rather than as a traceback out of the upload.
    """
    try:
        require_a_safe_base_url(api_base_url)
    except SnapshotUploadError as error:
        raise typer.BadParameter(str(error)) from error
    return api_base_url


def run_scan(
    root: Path,
    kind: SnapshotKind,
    api_base_url: str,
    token: str,
    batch_size: int,
    *,
    runtime: ContainerRuntime | None = None,
    lmod: LmodRuntime | None = None,
    exec_timeout: float = DEFAULT_EXEC_TIMEOUT_SECONDS,
    cache_dir: Path | None = None,
    clock: Callable[[], dt.datetime] = lambda: dt.datetime.now(tz=dt.UTC),
    client_factory: Callable[[], SnapshotClient] | None = None,
) -> SnapshotAccepted:
    """Scan `root` once and upload it; return the server's acknowledgement.

    The server enqueues the diff-and-apply rather than running it inline, so
    what comes back is confirmation that the snapshot was accepted, not the
    add/update/remove counts it will eventually produce. `exec_timeout`
    bounds each `apptainer exec` and is ignored when an explicit `runtime`
    is injected.

    Container scans read the last uploaded scan from `snapshot_cache` (so
    unchanged images skip their apptainer execs) and write it back only
    after the server accepts the upload — module scans have no such input
    and touch no cache. What is held back is a payload the scan *built*
    around a known gap: it carries the image's real digest, so it would
    satisfy the digest-skip forever and the gap could never heal. A payload
    *reused* from an earlier scan goes back in, carrying that scan's own
    digest — it is what the next failure falls back to in turn, and dropping
    it turned two consecutive failures on one image into a refusal that cost
    the whole root its upload. A scan that found nothing
    writes nothing back at all, because the server accepts such a snapshot
    and only refuses it later. `cache_dir=None` means the XDG default.

    A container scan can also raise `UntrustworthyImageScanError`, when an
    image still on disk could neither be scanned nor recovered from the
    cache. Note where that happens: before the client is built, so the
    refusal costs the run rather than uploading a snapshot whose omissions
    the server would apply as deletions.
    """
    container_result: ContainerScanResult | None = None
    if kind == 'module':
        packages = scan_module_root(root, lmod or RealLmodRuntime())
    else:
        container_result = scan_container_root(
            root,
            runtime or ApptainerRuntime(timeout_seconds=exec_timeout),
            previous_versions=load_previous_versions(root, kind, cache_dir),
        )
        packages = container_result.packages
    if not packages:
        # Not an error — a genuinely empty root uploads an empty snapshot —
        # but loud, because under full-snapshot semantics an empty upload
        # means "remove everything", and the server's refusal of a total
        # wipe happens in its background apply, where this collector never
        # sees it. Retiring a root is done by deleting it on the admin
        # screen, not by scanning it empty.
        logger.warning(
            'scan of %s found no packages; if this root is populated, the server '
            'will refuse the empty snapshot in its background apply and the '
            'catalogue will simply stop updating — check the collector log above '
            'for %s',
            root,
            'skipped images' if kind == 'container' else 'skipped modules',
        )
    snapshot_open = SnapshotOpen(
        root=str(root), kind=kind, scanned_at=clock(), collector_version=__version__
    )
    build_client = client_factory or (
        lambda: SnapshotClient(api_base_url, token=token, batch_size=batch_size)
    )
    client = build_client()
    try:
        acceptance = client.upload(snapshot_open, packages)
    finally:
        client.close()
    if container_result is not None:
        if packages:
            save_scan(root, kind, container_result.cacheable_packages, cache_dir)
        else:
            # `acceptance` is the API's answer, not the apply's: the server
            # refuses an empty snapshot for a populated root in its background
            # apply, which this collector never sees. Saving here would throw
            # away every payload the digest-skip needs on behalf of a snapshot
            # about to be discarded, so the one scan that already found
            # nothing would also cost the next one a full re-probe of the root.
            logger.warning(
                'not caching the empty scan of %s; the previous scan cache stands, '
                'so unchanged images can still be skipped next time',
                root,
            )
    return acceptance


@app.command()
def scan(
    root: Annotated[Path, typer.Option(help='Filesystem root to scan.')],
    kind: Annotated[str, typer.Option(help="'module' or 'container'.")],
    api_base_url: Annotated[str, typer.Option(help='Base URL of the ingest API.')],
    token: Annotated[
        str, typer.Option(help='Bearer token for the ingest API.', envvar='ILIFU_COLLECTOR_TOKEN')
    ],
    batch_size: Annotated[
        int, typer.Option(help='Packages per upload batch.')
    ] = DEFAULT_BATCH_SIZE,
    exec_timeout: Annotated[
        float,
        typer.Option(
            help='Seconds before one apptainer exec is abandoned (container roots).',
            envvar='ILIFU_COLLECTOR_EXEC_TIMEOUT',
        ),
    ] = DEFAULT_EXEC_TIMEOUT_SECONDS,
    cache_dir: Annotated[
        Path | None,
        typer.Option(
            help='Where the last uploaded scan is cached (container digest-skip). '
            'Defaults to $XDG_CACHE_HOME/ilifu-collector.',
            envvar='ILIFU_COLLECTOR_CACHE_DIR',
        ),
    ] = None,
) -> None:
    """Scan `root` once and upload the result."""
    snapshot_kind = _validate_kind(kind)
    _validate_api_base_url(api_base_url)
    _require_tool_for(snapshot_kind)
    try:
        acceptance = run_scan(
            root,
            snapshot_kind,
            api_base_url,
            token,
            batch_size,
            exec_timeout=exec_timeout,
            cache_dir=cache_dir,
        )
    except (LmodNotAvailableError, ApptainerNotAvailableError) as error:
        # Surfaced as a CLI error rather than a traceback: both are the
        # failure someone meets when they run the collector on the wrong
        # machine, and the fix (run it on a node that has the tool) is a
        # sentence.
        raise typer.BadParameter(str(error)) from error
    except UntrustworthyImageScanError as error:
        # Deliberately not a `BadParameter`: every argument was right, and
        # the root is where it should be — one image on it could not be
        # described truthfully, so `scan_container_root` refused to build a
        # snapshot and nothing was uploaded. Echoed and exited non-zero so a
        # systemd timer marks the unit failed instead of recording a
        # successful pass that changed nothing, and so the remedy (which is
        # a sentence, in the error itself) is not buried in a traceback.
        typer.echo(f'Error: {error}', err=True)
        raise typer.Exit(code=1) from error
    typer.echo(f'snapshot {acceptance.snapshot_id} {acceptance.status}')


class _DebouncedRescanHandler(FileSystemEventHandler):
    """Coalesces a burst of filesystem events into one rescan once things go quiet."""

    def __init__(
        self,
        on_settled: Callable[[], None],
        debounce_seconds: float,
        clock: Callable[[], float],
    ) -> None:
        self._on_settled = on_settled
        self._debounce_seconds = debounce_seconds
        self._clock = clock
        self._last_event_at: float | None = None

    def on_any_event(self, event: FileSystemEvent) -> None:
        self._last_event_at = self._clock()

    def settled(self) -> bool:
        """True once at least one event has fired and the debounce window has elapsed."""
        if self._last_event_at is None:
            return False
        return (self._clock() - self._last_event_at) >= self._debounce_seconds

    def consume(self) -> None:
        """Reset so the next call to `settled()` waits for a fresh event."""
        self._last_event_at = None

    def maybe_rescan(self) -> bool:
        """If settled, consume the event and invoke the callback. Return whether it fired."""
        if not self.settled():
            return False
        self.consume()
        self._on_settled()
        return True


def _watch_loop(
    handler: _DebouncedRescanHandler,
    poll_interval: float,
    sleep: Callable[[float], None],
    iterations: int | None = None,
) -> None:
    """Poll `handler` for a settled debounce window, forever unless `iterations` is given.

    A rescan that raises is logged and the loop continues. Most of what
    `run_scan` can fail with is transient by nature — a `spider` timeout, an
    upload the API refused, a directory that vanished mid-deploy — and a
    watcher exists to survive between events. Letting one escape ends the
    daemon, which under the `Restart=on-failure` unit `ANSIBLE_DEPLOY.md`
    recommends turns a persistent condition into a crash loop instead of a
    logged problem nobody has to guess at. That covers the one failure that
    is *not* transient, an image the scan refuses to misreport
    (`UntrustworthyImageScanError`), and deliberately so: a broken image can
    sit on a root for days, the catalogue is unharmed meanwhile, and the
    scan timer beside this daemon is what reports it as a failed unit.

    `Exception`, not `BaseException`: `KeyboardInterrupt` must still stop a
    `watch` running in a terminal.
    """
    completed = 0
    while iterations is None or completed < iterations:
        sleep(poll_interval)
        try:
            handler.maybe_rescan()
        except Exception:
            logger.exception('rescan failed; continuing to watch')
        completed += 1


@app.command()
def watch(
    root: Annotated[Path, typer.Option(help='Filesystem root to watch and rescan.')],
    kind: Annotated[str, typer.Option(help="'module' or 'container'.")],
    api_base_url: Annotated[str, typer.Option(help='Base URL of the ingest API.')],
    token: Annotated[
        str, typer.Option(help='Bearer token for the ingest API.', envvar='ILIFU_COLLECTOR_TOKEN')
    ],
    batch_size: Annotated[
        int, typer.Option(help='Packages per upload batch.')
    ] = DEFAULT_BATCH_SIZE,
    debounce_seconds: Annotated[
        float, typer.Option(help='Quiet period required before a rescan fires.')
    ] = 5.0,
    exec_timeout: Annotated[
        float,
        typer.Option(
            help='Seconds before one apptainer exec is abandoned (container roots).',
            envvar='ILIFU_COLLECTOR_EXEC_TIMEOUT',
        ),
    ] = DEFAULT_EXEC_TIMEOUT_SECONDS,
    cache_dir: Annotated[
        Path | None,
        typer.Option(
            help='Where the last uploaded scan is cached (container digest-skip). '
            'Defaults to $XDG_CACHE_HOME/ilifu-collector.',
            envvar='ILIFU_COLLECTOR_CACHE_DIR',
        ),
    ] = None,
) -> None:
    """Watch `root` for changes and rescan (debounced) whenever it settles."""
    snapshot_kind = _validate_kind(kind)
    _validate_api_base_url(api_base_url)
    _require_tool_for(snapshot_kind)

    def rescan() -> None:
        logger.info('rescanning %s', root)
        acceptance = run_scan(
            root,
            snapshot_kind,
            api_base_url,
            token,
            batch_size,
            exec_timeout=exec_timeout,
            cache_dir=cache_dir,
        )
        logger.info('rescan uploaded: snapshot %d %s', acceptance.snapshot_id, acceptance.status)

    handler = _DebouncedRescanHandler(rescan, debounce_seconds, time.monotonic)
    observer = Observer()
    observer.schedule(handler, str(root), recursive=True)
    observer.start()
    try:
        _watch_loop(handler, poll_interval=min(debounce_seconds, 1.0), sleep=time.sleep)
    finally:
        observer.stop()
        observer.join()
