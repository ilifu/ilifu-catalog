"""Staging storage for in-flight ingest snapshots.

A snapshot arrives in chunks — `POST .../snapshots` declares it, one or more
`POST .../snapshots/{id}/packages` calls accumulate its packages, and
`POST .../snapshots/{id}/complete` hands the whole thing to the diff engine
at once (`ilifu_catalog.software.ingest.apply_snapshot`, via the Celery task
in `tasks.py`). Something has to hold the accumulating packages between the
first of those calls and the last.

# NOTE: staged snapshots live in Django's cache framework (Redis in every
# real environment; an isolated in-process cache in tests), not in Postgres,
# and not on disk. Three properties of the problem point the same way: the
# payload is large (~1400 packages / ~4300 roff sources for a full snapshot),
# it is wholly transient — nothing here is meant to outlive one collector
# run — and a half-uploaded snapshot must never become visible to the diff
# engine, nor survive the collector dying mid-upload. A cache entry with a
# TTL gives all three for free: no new table or migration, no cleanup job to
# forget to run, and an abandoned snapshot simply falls out of the cache when
# its TTL lapses (see `OPEN_SNAPSHOT_TTL_SECONDS`) rather than accumulating
# forever. The one thing a cache entry does not give is durability — a Redis
# restart mid-upload silently drops whatever was staged — which is accepted
# here because the collector already reruns full, deterministic scans; a
# lost in-flight snapshot self-heals on the next rescan with no special
# recovery path required.
#
# The snapshot id itself (an `int`, per `ilifu_contracts.snapshot
# .SnapshotOpened`) comes from the same cache via an atomic `incr`, rather
# than a database sequence, for the same reason: no row is ever created for
# an in-flight snapshot, so there is nothing for a sequence to be a sequence
# of.

## One key per batch, not one key per snapshot

A snapshot is stored as a small *metadata* entry (the declaration, which
batch indices have arrived and how big each was, and whether it is complete)
plus one entry per batch holding that batch's packages. Nothing ever reads or
rewrites the whole payload except `take_completed_snapshot`, once, at the end.

That split is doing two jobs at once.

**It bounds the write cost.** Accumulating into a single entry means every
batch reads back, extends and rewrites everything staged so far, so the
serialisation cost over an upload is quadratic in the number of batches — at
the collector's documented ~28 batches of a payload measured in tens of
megabytes, that is most of a gigabyte of pickling to store the payload once.
Writing each batch to its own key is linear. The same split also makes
`peek_snapshot` cheap, which matters because `api.py` calls it on *every*
batch request purely to re-authorise the declared root.

**It makes staging idempotent.** A batch is stored under the index the
collector assigned it (`SnapshotBatch.batch_index`), so re-delivering a batch
overwrites its own slot instead of appending a second copy. See that field's
docstring for why the collector cannot avoid re-delivering.

## Which cache, and why not the default one

Staging deliberately runs on its own cache alias (`INGEST_CACHE_ALIAS`),
pointed at its own Redis database — not the `default` alias that also backs
the public list's rendered HTML. A snapshot in flight is orders of magnitude
larger than everything else this application caches put together, and it is
the one cached thing whose loss is not self-correcting within the request
that noticed. Keeping it apart means a `cache.clear()` of the application
cache cannot discard an upload in progress, and the two can be given
different Redis instances the day the sizes justify it. This is the same
reasoning `.env.example` already applies to keeping the Celery broker on its
own logical database.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from django.core.cache import caches
from django.core.cache.backends.base import BaseCache

from ilifu_contracts.snapshot import (
    ManPagePayload,
    PackagePayload,
    SnapshotBatch,
    SnapshotOpen,
)

logger = logging.getLogger(__name__)

_CACHE_KEY_PREFIX = 'ingest:snapshot:'
_ID_COUNTER_CACHE_KEY = 'ingest:snapshot:next-id'

#: Django cache alias staging uses. See the module docstring's "Which cache".
INGEST_CACHE_ALIAS = 'ingest'

#: How long a snapshot with no activity is kept before it is treated as
#: abandoned. Renewed on every batch (`stage_batch`), so a slow-but-active
#: upload of a full ~4300-manpage snapshot is never penalised for taking a
#: while — only a collector that dies mid-upload and never calls back.
OPEN_SNAPSHOT_TTL_SECONDS = 60 * 60

#: How long a *completed* snapshot's staging entry survives afterwards, and
#: therefore how long the Celery worker has to actually run the apply before
#: the snapshot is gone.
#:
#: This was ten minutes, which is a comfortable margin against the apply
#: itself and no margin at all against the *queue*: a worker restart, a
#: redeploy, or a backlog of other full-root applies can all put more than
#: ten minutes between `/complete` returning 202 and this snapshot's task
#: being picked up. Past that point `take_completed_snapshot` finds nothing,
#: and — since the collector has long since been told the snapshot was
#: accepted — the scan is lost with nobody to tell. An hour makes that
#: outcome rare rather than routine; `tasks.py` logs it at ERROR so that when
#: it does happen it is visible rather than inferred. Closing the window
#: entirely means staging somewhere durable, which is a larger change than
#: this constant.
COMPLETED_SNAPSHOT_RETENTION_SECONDS = 60 * 60

#: TTL on an individual batch entry. Unlike the metadata entry's TTL this one
#: is *not* renewed as later batches arrive — renewing every batch on every
#: request would put the per-request cost back in proportion to the upload so
#: far, which is what this design exists to avoid. It is instead set once,
#: generously: the budget covers a full upload window plus the completed
#: snapshot's retention, measured from whenever the *first* batch landed. An
#: upload slow enough to exhaust it loses a batch, which
#: `take_completed_snapshot` detects and reports rather than applying a
#: snapshot with a hole in it.
STAGED_BATCH_TTL_SECONDS = OPEN_SNAPSHOT_TTL_SECONDS + COMPLETED_SNAPSHOT_RETENTION_SECONDS


class UnknownSnapshotError(Exception):
    """No staged snapshot exists for this id: never opened, expired, or evicted."""

    def __init__(self, snapshot_id: int) -> None:
        self.snapshot_id = snapshot_id
        super().__init__(f'no staged snapshot with id {snapshot_id}')


class SnapshotAlreadyCompletedError(Exception):
    """A batch arrived for a snapshot whose `/complete` has already been called."""

    def __init__(self, snapshot_id: int) -> None:
        self.snapshot_id = snapshot_id
        super().__init__(f'snapshot {snapshot_id} has already been completed')


class PackageCountMismatchError(Exception):
    """The collector's declared `package_count` disagrees with what was staged."""

    def __init__(self, *, expected: int, received: int) -> None:
        self.expected = expected
        self.received = received
        super().__init__(f'declared package_count={expected} but received {received} packages')


@dataclass
class StagedSnapshot:
    """Metadata for one in-flight snapshot. Deliberately holds no packages.

    `batch_sizes` maps a received batch's index to how many packages it
    carried, which is everything the staging protocol needs to know without
    reading a single package back: which batch keys to collect at completion,
    and what the running package total is to check `package_count` against.
    """

    declaration: SnapshotOpen
    batch_sizes: dict[int, int] = field(default_factory=dict)
    completed: bool = False

    @property
    def package_count(self) -> int:
        """How many packages have been staged across every batch received."""
        return sum(self.batch_sizes.values())


@dataclass(frozen=True)
class CompletedSnapshot:
    """A completed snapshot's batches reassembled into one package list.

    A distinct type from `StagedSnapshot` on purpose: this is the only shape
    that ever carries the full payload, produced at exactly one point
    (`take_completed_snapshot`) and handed straight to the diff engine. Nothing
    can accidentally hold the whole snapshot in memory by touching the
    metadata object.
    """

    declaration: SnapshotOpen
    packages: list[PackagePayload]


@dataclass(frozen=True)
class CompletionOutcome:
    """The result of calling `complete_snapshot`."""

    staged: StagedSnapshot
    already_completed: bool


def _resolve_cache(cache: BaseCache | None) -> BaseCache:
    """The ingest cache, unless a caller (a test) supplied its own.

    Resolved per call rather than bound as a default argument at import time:
    `caches[...]` is only meaningful once settings are configured, and binding
    it into a signature would freeze one backend instance for the process.
    """
    return caches[INGEST_CACHE_ALIAS] if cache is None else cache


def _cache_key(snapshot_id: int) -> str:
    return f'{_CACHE_KEY_PREFIX}{snapshot_id}'


def _batch_cache_key(snapshot_id: int, batch_index: int) -> str:
    return f'{_CACHE_KEY_PREFIX}{snapshot_id}:batch:{batch_index}'


def _next_snapshot_id(cache: BaseCache) -> int:
    # `add` only ever succeeds the first time any process calls it, so the
    # counter is seeded exactly once; `incr` is atomic on every cache backend
    # Django ships, including the Redis backend used in every real
    # deployment, which is what keeps concurrently-opened snapshots from ever
    # colliding on an id.
    cache.add(_ID_COUNTER_CACHE_KEY, 0, timeout=None)
    return int(cache.incr(_ID_COUNTER_CACHE_KEY))


def open_snapshot(declaration: SnapshotOpen, *, cache: BaseCache | None = None) -> int:
    """Start staging a new snapshot for `declaration`, returning its id."""
    cache = _resolve_cache(cache)
    snapshot_id = _next_snapshot_id(cache)
    cache.set(
        _cache_key(snapshot_id),
        StagedSnapshot(declaration=declaration),
        timeout=OPEN_SNAPSHOT_TTL_SECONDS,
    )
    return snapshot_id


def peek_snapshot(snapshot_id: int, *, cache: BaseCache | None = None) -> StagedSnapshot | None:
    """Read a staged snapshot's metadata without renewing its TTL or mutating it.

    Used to look up which root a snapshot declared (to authorise a batch or a
    `/complete` call) without that lookup itself counting as activity. Reads
    only the metadata entry, never a batch — see the module docstring.
    """
    result: StagedSnapshot | None = _resolve_cache(cache).get(_cache_key(snapshot_id))
    return result


def _require_staged(snapshot_id: int, cache: BaseCache) -> StagedSnapshot:
    staged = peek_snapshot(snapshot_id, cache=cache)
    if staged is None:
        raise UnknownSnapshotError(snapshot_id)
    return staged


def resolve_manpage_blobs(batch: SnapshotBatch) -> list[PackagePayload]:
    """Expand each man page's `roff_sha256` back into the roff itself.

    The collector ships one copy of each distinct roff in `batch.blobs` and
    has every man page that shares it carry only the digest — on the real
    cluster 6,448 man pages are 3,469 distinct blobs. That deduplication is a
    transport concern and nothing below this line should know about it, so it
    is undone here, before anything is staged: `stage_batch`, the diff engine
    and the renderer all keep seeing a man page as a name, a section and its
    full text.

    Every referenced digest is guaranteed present, and guaranteed to be the
    true digest of its content, by `SnapshotBatch`'s own validators — so a
    missing blob is a 422 at the contract boundary rather than a `KeyError`
    here or, far worse, a man page silently stored with no text.
    """
    if not batch.blobs:
        return batch.packages

    return [
        package.model_copy(
            update={
                'versions': [
                    version.model_copy(
                        update={
                            'manpages': [
                                _with_resolved_roff(manpage, batch.blobs)
                                for manpage in version.manpages
                            ]
                        }
                    )
                    for version in package.versions
                ]
            }
        )
        for package in batch.packages
    ]


def _with_resolved_roff(manpage: ManPagePayload, blobs: dict[str, str]) -> ManPagePayload:
    if manpage.roff_sha256 is None:
        return manpage
    # Rebuilt rather than `model_copy`d so the payload is revalidated: the
    # roff/digest pair is an exclusive-or, and a copy that set one without
    # clearing the other would produce a model the contract forbids.
    return ManPagePayload(
        name=manpage.name, section=manpage.section, roff=blobs[manpage.roff_sha256]
    )


def stage_batch(
    snapshot_id: int,
    batch_index: int,
    packages: list[PackagePayload],
    *,
    cache: BaseCache | None = None,
) -> int:
    """Store one batch under its own index, returning the total staged so far.

    Idempotent in `batch_index`: staging the same index twice replaces it
    rather than appending, so a collector retrying a batch whose response was
    lost converges on the same staged state instead of doubling its packages.
    """
    cache = _resolve_cache(cache)
    staged = _require_staged(snapshot_id, cache)
    if staged.completed:
        raise SnapshotAlreadyCompletedError(snapshot_id)

    cache.set(
        _batch_cache_key(snapshot_id, batch_index), packages, timeout=STAGED_BATCH_TTL_SECONDS
    )
    staged.batch_sizes[batch_index] = len(packages)
    cache.set(_cache_key(snapshot_id), staged, timeout=OPEN_SNAPSHOT_TTL_SECONDS)
    return staged.package_count


def complete_snapshot(
    snapshot_id: int, expected_package_count: int, *, cache: BaseCache | None = None
) -> CompletionOutcome:
    """Validate `expected_package_count` and mark the snapshot ready for the diff engine.

    Safe to call twice: a repeat call against an already-completed snapshot
    returns `already_completed=True` rather than re-validating the count or
    raising, so a collector retrying after a dropped response is never
    penalised for it.
    """
    cache = _resolve_cache(cache)
    staged = _require_staged(snapshot_id, cache)
    if staged.completed:
        return CompletionOutcome(staged=staged, already_completed=True)
    if staged.package_count != expected_package_count:
        raise PackageCountMismatchError(
            expected=expected_package_count, received=staged.package_count
        )
    staged.completed = True
    cache.set(_cache_key(snapshot_id), staged, timeout=COMPLETED_SNAPSHOT_RETENTION_SECONDS)
    return CompletionOutcome(staged=staged, already_completed=False)


def take_completed_snapshot(
    snapshot_id: int, *, cache: BaseCache | None = None
) -> CompletedSnapshot | None:
    """Reassemble a completed snapshot's batches for the Celery task to apply.

    Returns `None` for a snapshot that does not exist, has expired, was never
    completed, or has lost a batch to expiry — the task logs and drops these
    rather than raising, since by the time it runs there is no HTTP requester
    left to hand an error back to.

    A missing batch is reported rather than skipped. Applying a snapshot with
    a hole in it would be worse than applying none of it: the diff engine
    treats a full snapshot as authoritative, so packages absent only because
    their batch expired would be *deleted* from the catalogue as though the
    collector had reported them gone.
    """
    cache = _resolve_cache(cache)
    staged = peek_snapshot(snapshot_id, cache=cache)
    if staged is None or not staged.completed:
        return None

    packages: list[PackagePayload] = []
    for batch_index in sorted(staged.batch_sizes):
        batch: list[PackagePayload] | None = cache.get(_batch_cache_key(snapshot_id, batch_index))
        if batch is None:
            logger.error(
                'snapshot %s: batch %d is missing from staging (expired before the apply ran); '
                'refusing to apply a partial snapshot for root %r',
                snapshot_id,
                batch_index,
                staged.declaration.root,
            )
            return None
        packages.extend(batch)

    return CompletedSnapshot(declaration=staged.declaration, packages=packages)
