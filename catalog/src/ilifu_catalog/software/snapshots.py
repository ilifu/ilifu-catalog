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
"""

from __future__ import annotations

from dataclasses import dataclass, field

from django.core.cache import cache as django_cache
from django.core.cache.backends.base import BaseCache

from ilifu_contracts.snapshot import PackagePayload, SnapshotOpen

_CACHE_KEY_PREFIX = 'ingest:snapshot:'
_ID_COUNTER_CACHE_KEY = 'ingest:snapshot:next-id'

#: How long a snapshot with no activity is kept before it is treated as
#: abandoned. Renewed on every batch (`stage_batch`), so a slow-but-active
#: upload of a full ~4300-manpage snapshot is never penalised for taking a
#: while — only a collector that dies mid-upload and never calls back.
OPEN_SNAPSHOT_TTL_SECONDS = 60 * 60

#: How long a *completed* snapshot's staging entry survives afterwards. Its
#: only remaining job at that point is answering a repeated `/complete` call
#: idempotently instead of 404ing, and letting the Celery task read it once —
#: both comfortably inside this window.
COMPLETED_SNAPSHOT_RETENTION_SECONDS = 60 * 10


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
    """Everything staged so far for one in-flight snapshot."""

    declaration: SnapshotOpen
    packages: list[PackagePayload] = field(default_factory=list)
    completed: bool = False


@dataclass(frozen=True)
class CompletionOutcome:
    """The result of calling `complete_snapshot`."""

    staged: StagedSnapshot
    already_completed: bool


def _cache_key(snapshot_id: int) -> str:
    return f'{_CACHE_KEY_PREFIX}{snapshot_id}'


def _next_snapshot_id(cache: BaseCache) -> int:
    # `add` only ever succeeds the first time any process calls it, so the
    # counter is seeded exactly once; `incr` is atomic on every cache backend
    # Django ships, including the Redis backend used in every real
    # deployment, which is what keeps concurrently-opened snapshots from ever
    # colliding on an id.
    cache.add(_ID_COUNTER_CACHE_KEY, 0, timeout=None)
    return int(cache.incr(_ID_COUNTER_CACHE_KEY))


def open_snapshot(declaration: SnapshotOpen, *, cache: BaseCache = django_cache) -> int:
    """Start staging a new snapshot for `declaration`, returning its id."""
    snapshot_id = _next_snapshot_id(cache)
    cache.set(
        _cache_key(snapshot_id),
        StagedSnapshot(declaration=declaration),
        timeout=OPEN_SNAPSHOT_TTL_SECONDS,
    )
    return snapshot_id


def peek_snapshot(snapshot_id: int, *, cache: BaseCache = django_cache) -> StagedSnapshot | None:
    """Read a staged snapshot without renewing its TTL or otherwise mutating it.

    Used to look up which root a snapshot declared (to authorise a batch or a
    `/complete` call) without that lookup itself counting as activity.
    """
    result: StagedSnapshot | None = cache.get(_cache_key(snapshot_id))
    return result


def _require_staged(snapshot_id: int, cache: BaseCache) -> StagedSnapshot:
    staged = peek_snapshot(snapshot_id, cache=cache)
    if staged is None:
        raise UnknownSnapshotError(snapshot_id)
    return staged


def stage_batch(
    snapshot_id: int, packages: list[PackagePayload], *, cache: BaseCache = django_cache
) -> int:
    """Append `packages` to the snapshot's staged packages, returning the new total."""
    staged = _require_staged(snapshot_id, cache)
    if staged.completed:
        raise SnapshotAlreadyCompletedError(snapshot_id)
    staged.packages.extend(packages)
    cache.set(_cache_key(snapshot_id), staged, timeout=OPEN_SNAPSHOT_TTL_SECONDS)
    return len(staged.packages)


def complete_snapshot(
    snapshot_id: int, expected_package_count: int, *, cache: BaseCache = django_cache
) -> CompletionOutcome:
    """Validate `expected_package_count` and mark the snapshot ready for the diff engine.

    Safe to call twice: a repeat call against an already-completed snapshot
    returns `already_completed=True` rather than re-validating the count or
    raising, so a collector retrying after a dropped response never risks a
    second apply being enqueued.
    """
    staged = _require_staged(snapshot_id, cache)
    if staged.completed:
        return CompletionOutcome(staged=staged, already_completed=True)
    if len(staged.packages) != expected_package_count:
        raise PackageCountMismatchError(
            expected=expected_package_count, received=len(staged.packages)
        )
    staged.completed = True
    cache.set(_cache_key(snapshot_id), staged, timeout=COMPLETED_SNAPSHOT_RETENTION_SECONDS)
    return CompletionOutcome(staged=staged, already_completed=False)


def take_completed_snapshot(
    snapshot_id: int, *, cache: BaseCache = django_cache
) -> StagedSnapshot | None:
    """Fetch a completed snapshot's staged data for the Celery task to apply.

    Returns `None` for a snapshot that does not exist, has expired, or was
    never completed — the task logs and drops these rather than raising,
    since by the time it runs there is no HTTP requester left to hand an
    error back to.
    """
    staged = peek_snapshot(snapshot_id, cache=cache)
    if staged is None or not staged.completed:
        return None
    return staged
