"""The chunked ingest HTTP API the collector posts snapshots to.

    POST /api/ingest/snapshots               declare a root + kind, get a snapshot_id back
    POST /api/ingest/snapshots/{id}/packages accept one batch of packages
    POST /api/ingest/snapshots/{id}/complete validate the count, enqueue the apply, return

Every view here is a thin translation layer: request body -> `snapshots.py`
staging call -> either a response or an `HttpError` mapped from whichever
exception `snapshots.py` raised. All of the actual diff-and-apply logic lives
in `ingest.py`, run from `tasks.py`, off this request/response cycle
entirely — this module never calls `apply_snapshot` itself.

Authorisation is scope-checked on every one of the three endpoints, not just
the first: a batch or a `/complete` call is re-checked against the root the
snapshot *declared* at open time, so a valid token for a different root can
never write into (or complete) a snapshot it does not own, even if it somehow
learned that snapshot's id.
"""

from __future__ import annotations

from typing import cast

from django.http import HttpRequest
from ninja import NinjaAPI, Router, Schema
from ninja.errors import HttpError

from ilifu_catalog.software.auth import CollectorTokenAuth
from ilifu_catalog.software.models import CollectorToken
from ilifu_catalog.software.snapshots import (
    PackageCountMismatchError,
    SnapshotAlreadyCompletedError,
    UnknownSnapshotError,
    complete_snapshot,
    open_snapshot,
    peek_snapshot,
    resolve_manpage_blobs,
    stage_batch,
)
from ilifu_catalog.software.tasks import apply_pending_snapshot
from ilifu_contracts.snapshot import (
    SnapshotAccepted,
    SnapshotBatch,
    SnapshotComplete,
    SnapshotOpen,
    SnapshotOpened,
)

router = Router(tags=['ingest'])


class BatchAccepted(Schema):
    """Response to `POST .../packages`: how many packages are staged so far."""

    snapshot_id: int
    received_packages: int


class _AuthenticatedRequest(HttpRequest):
    """`HttpRequest` shape after ninja's `auth=` callable has run.

    Ninja sets `request.auth` to whatever `CollectorTokenAuth.authenticate`
    returned; plain `HttpRequest` declares no such attribute. Casting to this
    subclass at the one point each view reads it is what lets every other
    line just write `request.auth` and have mypy agree it is a
    `CollectorToken`, without an `# type: ignore` at every call site.
    """

    auth: CollectorToken


def _authenticated_token(request: HttpRequest) -> CollectorToken:
    return cast(_AuthenticatedRequest, request).auth


def _require_authorized(auth_token: CollectorToken, declaration: SnapshotOpen) -> None:
    """Reject a request whose token is not scoped to an enabled root it names.

    Deliberately does not distinguish "no such scan root exists" from "this
    token isn't allowed to write it" from "that root is disabled" — all three
    come back as 403, since from the collector's side the remedy is the same
    (ask an admin to register/scope/enable the root) and conflating them
    avoids leaking which scan roots exist to a token that has no business with
    them.

    `enabled=True` is part of the filter, not decoration. The flag is written
    by the admin screen's root table and used to be read by exactly one query
    — the one that flags roots for rescan — so a disabled root went on
    accepting and applying snapshots for ever. An admin who unticks it to stop
    a root believes they have stopped it, and both this repo's docs and the
    deployment contract described disabling as a way to retire one. Checked on
    all three endpoints, so disabling also halts a scan already in flight
    rather than letting it complete into a root that was just switched off —
    and re-checked by `tasks.apply_pending_snapshot`, because a snapshot
    `/complete` accepted can still be sitting in the queue when the admin
    unticks the root.

    Disabling is a pause; deleting is the retirement that cascades away the
    root's versions.
    """
    if not auth_token.allowed_roots.filter(
        path=declaration.root, kind=declaration.kind, enabled=True
    ).exists():
        raise HttpError(
            403,
            f'token {auth_token.name!r} is not scoped to root '
            f'{declaration.root!r} ({declaration.kind})',
        )


def _require_declaration(snapshot_id: int) -> SnapshotOpen:
    staged = peek_snapshot(snapshot_id)
    if staged is None:
        raise HttpError(404, f'no staged snapshot with id {snapshot_id}')
    return staged.declaration


@router.post('/snapshots', response=SnapshotOpened, auth=CollectorTokenAuth())
def open_snapshot_view(request: HttpRequest, payload: SnapshotOpen) -> SnapshotOpened:
    """Declare a snapshot's root + kind and start staging it."""
    _require_authorized(_authenticated_token(request), payload)
    snapshot_id = open_snapshot(payload)
    return SnapshotOpened(snapshot_id=snapshot_id)


@router.post('/snapshots/{snapshot_id}/packages', response=BatchAccepted, auth=CollectorTokenAuth())
def add_packages_view(
    request: HttpRequest, snapshot_id: int, payload: SnapshotBatch
) -> BatchAccepted:
    """Accept one batch of packages into an already-opened snapshot.

    # NOTE: blobs are re-expanded *before* staging, so what Redis holds is the
    # full ~29 MB form of a real root rather than the ~3.4 MB deduplicated one
    # the wire carried. That is the deliberate trade — nothing below this line
    # should have to know the blob encoding exists — but it means the Redis
    # sizing note in `ANSIBLE_DEPLOY.md` is describing the expanded figure.
    # The failure mode is safe rather than silent: `take_completed_snapshot`
    # refuses a snapshot whose batches were evicted instead of applying a
    # partial one.
    """
    declaration = _require_declaration(snapshot_id)
    _require_authorized(_authenticated_token(request), declaration)
    try:
        received = stage_batch(snapshot_id, payload.batch_index, resolve_manpage_blobs(payload))
    except UnknownSnapshotError as error:
        raise HttpError(404, str(error)) from error
    except SnapshotAlreadyCompletedError as error:
        raise HttpError(409, str(error)) from error
    return BatchAccepted(snapshot_id=snapshot_id, received_packages=received)


@router.post(
    '/snapshots/{snapshot_id}/complete', response=SnapshotAccepted, auth=CollectorTokenAuth()
)
def complete_snapshot_view(
    request: HttpRequest, snapshot_id: int, payload: SnapshotComplete
) -> SnapshotAccepted:
    """Validate the declared package count and enqueue the apply.

    Safe to call twice: completing an already-completed snapshot again
    re-validates nothing and returns the same accepted response (see
    `snapshots.complete_snapshot`).
    """
    # NOTE: the enqueue is unconditional — it deliberately does *not* skip an
    # already-completed snapshot. Marking a snapshot complete and enqueueing
    # its apply are two steps that cannot be made atomic (one writes to the
    # cache, the other to the broker), so the failure to design around is the
    # gap between them: if `.delay()` raises, the snapshot is already flagged
    # completed, and a guard on `already_completed` would mean the collector's
    # retry — the one remaining chance to schedule the work — is exactly the
    # call that declines to schedule it. The snapshot would sit staged and
    # accepted until its TTL lapsed, with the collector already told 202 and
    # nothing anywhere reporting a failure.
    #
    # Enqueueing every time removes that state entirely, and costs only a
    # redundant task run in the case it is insuring against, because
    # `apply_snapshot` is idempotent by construction: a second apply of the
    # same snapshot compares every value against what is stored, finds no
    # differences, and writes no change events. That property is load-bearing
    # here rather than incidental — see `ingest.py`'s module docstring.
    #
    # The order below matters for the same reason: `complete_snapshot` runs
    # first so the staged entry is already flagged completed by the time a
    # worker can pick the task up. Enqueueing first would open a race where a
    # fast worker finds a snapshot not yet marked complete and drops it.
    declaration = _require_declaration(snapshot_id)
    _require_authorized(_authenticated_token(request), declaration)
    try:
        complete_snapshot(snapshot_id, payload.package_count)
    except UnknownSnapshotError as error:
        raise HttpError(404, str(error)) from error
    except PackageCountMismatchError as error:
        raise HttpError(409, str(error)) from error

    apply_pending_snapshot.delay(snapshot_id)
    return SnapshotAccepted(snapshot_id=snapshot_id)


# `/api/docs` and `/api/openapi.json` are disabled outright, in every
# environment. They exposed the ingest contract's endpoint paths and payload
# schemas to anonymous callers; the collector — this API's only client —
# reads `contracts/`, not a schema browser, so the surface was pure
# disclosure. This closed what the README's "Open" list used to rank first.
api = NinjaAPI(
    urls_namespace='ingest',
    title='ilifu Software Catalog ingest API',
    docs_url=None,
    openapi_url=None,
)
api.add_router('/ingest', router)
