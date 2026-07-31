"""The Celery task that applies a completed snapshot via the diff engine.

`POST .../snapshots/{id}/complete` only validates the collector's declared
package count and enqueues `apply_pending_snapshot`, then returns immediately
— ingest must never block the API, and a full ~1400-package diff-and-apply
is exactly the kind of work that would. This module is where that work
actually happens, off the request/response cycle entirely.
"""

from __future__ import annotations

import logging
from typing import Any

from ilifu_catalog.celery import app
from ilifu_catalog.software.ingest import EmptySnapshotError, apply_snapshot
from ilifu_catalog.software.models import ScanRoot
from ilifu_catalog.software.snapshots import take_completed_snapshot

logger = logging.getLogger(__name__)


# NOTE: bound to `ilifu_catalog.celery.app` explicitly (`@app.task`) rather
# than the more common `@shared_task`. `shared_task` resolves against
# celery's global "current app" thread-local at call time, which is fine for
# reusable library code that must work with an app it has never seen — but
# this project has exactly one app, and under pytest that thread-local is not
# reliably the one `config_from_object` configured (observed in practice:
# `task_always_eager` silently reading back `False` and the task trying to
# reach a default RabbitMQ broker). Importing `app` directly removes the
# ambiguity: this task is always bound to the one Celery app this project
# has, full stop.
#
# `# type: ignore[untyped-decorator]`: celery ships no `py.typed` marker (see
# the same caveat on the `Celery` import in `celery.py`), so mypy sees
# `app.task(...)` as untyped and would otherwise mark this whole function
# untyped too, silencing every other check in it.
@app.task(name='ilifu_catalog.software.apply_pending_snapshot')  # type: ignore[untyped-decorator]
def apply_pending_snapshot(snapshot_id: int) -> dict[str, Any]:
    """Apply the snapshot staged under `snapshot_id`, if it is still there.

    Logs and returns `{}` — rather than raising — when there is nothing left
    to apply, or when the scan root it names no longer exists: by the time
    this task runs there is no HTTP requester left on the other end to hand
    an error back to. Running twice for one snapshot is expected rather than
    exceptional (`api.py` enqueues on every `/complete`, including a retry)
    and is harmless, because `apply_snapshot` is idempotent.

    # NOTE: "nothing staged" is logged at ERROR, not WARNING. Staging is not
    # consumed on read, so a second run of this task for a snapshot that is
    # still cached finds it and re-applies it — which means reaching this
    # branch does not indicate a duplicate run. It indicates the staged entry
    # is *gone*: it outlived `COMPLETED_SNAPSHOT_RETENTION_SECONDS`, or a
    # batch of it did. Either way a scan the collector was told had been
    # accepted will never be applied, and this line is the only place that
    # fact surfaces at all.
    """
    staged = take_completed_snapshot(snapshot_id)
    if staged is None:
        logger.error(
            'snapshot %s: nothing left to apply — the staged snapshot expired before this task '
            'ran, so an accepted scan has been lost and the root keeps its previous contents '
            'until the collector uploads again',
            snapshot_id,
        )
        return {}

    declaration = staged.declaration
    # `enabled=True`, matching `api._require_authorized`: disabling a root
    # must also halt an apply that was already queued when the admin unticked
    # it, or the root's contents change under a row showing `off`.
    scan_root = ScanRoot.objects.filter(
        path=declaration.root, kind=declaration.kind, enabled=True
    ).first()
    if scan_root is None:
        logger.error(
            'snapshot %s: scan root %r (%s) no longer exists or is disabled, dropping',
            snapshot_id,
            declaration.root,
            declaration.kind,
        )
        return {}

    try:
        report = apply_snapshot(
            scan_root=scan_root, declaration=declaration, packages=staged.packages
        )
    except EmptySnapshotError as error:
        # Logged and swallowed rather than raised, for the same reason as the
        # two branches above: there is no HTTP requester left to hand an error
        # to, and letting it escape only turns one refused apply into Celery
        # retries of a snapshot that will be refused identically every time.
        # The root keeps its contents, which is the whole point of refusing.
        logger.error('snapshot %s refused: %s', snapshot_id, error)
        return {}

    result = report.as_snapshot_result().model_dump()
    logger.info('snapshot %s applied: %s', snapshot_id, result)
    return result
