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
    """Reject a request whose token is not scoped to the root it names.

    Deliberately does not distinguish "no such scan root exists" from "this
    token isn't allowed to write it" — both come back as 403, since from the
    collector's side the remedy is the same (ask an admin to register/scope
    the root) and conflating them avoids leaking which scan roots exist to a
    token that has no business with them.
    """
    if not auth_token.allowed_roots.filter(path=declaration.root, kind=declaration.kind).exists():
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
    """Accept one batch of packages into an already-opened snapshot."""
    declaration = _require_declaration(snapshot_id)
    _require_authorized(_authenticated_token(request), declaration)
    try:
        received = stage_batch(snapshot_id, payload.packages)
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
    returns the same accepted response without re-validating the count or
    enqueueing a second apply (see `snapshots.complete_snapshot`).
    """
    declaration = _require_declaration(snapshot_id)
    _require_authorized(_authenticated_token(request), declaration)
    try:
        outcome = complete_snapshot(snapshot_id, payload.package_count)
    except UnknownSnapshotError as error:
        raise HttpError(404, str(error)) from error
    except PackageCountMismatchError as error:
        raise HttpError(409, str(error)) from error

    if not outcome.already_completed:
        apply_pending_snapshot.delay(snapshot_id)
    return SnapshotAccepted(snapshot_id=snapshot_id)


api = NinjaAPI(urls_namespace='ingest', title='ilifu Software Catalog ingest API')
api.add_router('/ingest', router)
