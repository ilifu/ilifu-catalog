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
from ilifu_catalog.software.ingest import apply_snapshot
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
    to apply (the staged entry expired, or a duplicate task run already
    consumed it) or when the scan root it names no longer exists: by the
    time this task runs there is no HTTP requester left on the other end to
    hand an error back to, and `apply_snapshot` itself is idempotent, so a
    second, redundant run of this task for the same snapshot is harmless.
    """
    staged = take_completed_snapshot(snapshot_id)
    if staged is None:
        logger.warning(
            'snapshot %s: nothing staged to apply (expired, or already applied)', snapshot_id
        )
        return {}

    declaration = staged.declaration
    scan_root = ScanRoot.objects.filter(path=declaration.root, kind=declaration.kind).first()
    if scan_root is None:
        logger.error(
            'snapshot %s: scan root %r (%s) no longer exists, dropping',
            snapshot_id,
            declaration.root,
            declaration.kind,
        )
        return {}

    report = apply_snapshot(scan_root=scan_root, declaration=declaration, packages=staged.packages)
    result = report.as_snapshot_result().model_dump()
    logger.info('snapshot %s applied: %s', snapshot_id, result)
    return result
