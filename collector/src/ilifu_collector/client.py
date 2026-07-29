"""Chunked upload of a full snapshot to the ingest API.

A full scan is one root: ~1400 packages carrying ~4300 man page roff
sources, too much for one request. `SnapshotClient.upload` walks the three
ingest endpoints in order — open, N package batches, complete.

Every failure leaves this module as a `SnapshotUploadError`, never as a bare
`httpx` exception, and the two kinds of failure are treated differently
because they call for different things:

- **Transient** — a connection error, or 5xx. Retried with backoff, and
  reported only once the retries are exhausted. Retrying a *batch* is only
  safe because each one carries a `batch_index` the server stages it under
  (see `SnapshotBatch.batch_index`); without that, a retry after a lost
  response would stage the same packages twice.
- **Refused** — 422 (the payload does not satisfy the contract) or any other
  4xx: 401/403 for a token that is missing, wrong, or not scoped to the root
  it named, 404 for a snapshot that expired mid-upload, 409 for a package
  count that disagrees. None of these change on a second attempt, so they are
  raised immediately, carrying the server's own response body — which is
  where the server explains what to fix.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterator
from typing import Final

import httpx

from ilifu_contracts.snapshot import (
    PackagePayload,
    SnapshotAccepted,
    SnapshotBatch,
    SnapshotComplete,
    SnapshotOpen,
    SnapshotOpened,
)

logger = logging.getLogger(__name__)

# NOTE: at ~1400 packages per root, a batch of 50 keeps a full scan to ~28
# package-batch requests plus open/complete — few enough that a handful of
# retried requests is cheap — while keeping any single request body (roff
# source for every man page in the batch included) comfortably away from
# common reverse-proxy body-size limits, even for a batch weighted toward
# man-page-heavy packages.
DEFAULT_BATCH_SIZE: Final = 50
DEFAULT_MAX_RETRIES: Final = 3
DEFAULT_BACKOFF_SECONDS: Final = 1.0

_CONTRACT_REJECTED_STATUS = 422


class SnapshotUploadError(Exception):
    """Raised when the ingest API rejects a snapshot request, or retries are exhausted."""


def _chunked(
    packages: list[PackagePayload], batch_size: int
) -> Iterator[tuple[int, list[PackagePayload]]]:
    """Yield `(batch index, batch)` pairs. The index goes on the wire.

    See `SnapshotBatch.batch_index`: it is what lets the server treat a
    re-delivered batch as a replacement rather than an addition, which is what
    makes `_request_with_retry` safe to use for a batch POST at all.
    """
    for batch_index, start in enumerate(range(0, len(packages), batch_size)):
        yield batch_index, packages[start : start + batch_size]


class SnapshotClient:
    """Uploads one full snapshot to the ingest API, chunked into package batches."""

    def __init__(
        self,
        base_url: str,
        *,
        token: str = '',
        batch_size: int = DEFAULT_BATCH_SIZE,
        max_retries: int = DEFAULT_MAX_RETRIES,
        backoff_seconds: float = DEFAULT_BACKOFF_SECONDS,
        client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._batch_size = batch_size
        self._max_retries = max_retries
        self._backoff_seconds = backoff_seconds
        self._sleep = sleep
        self._client = client or httpx.Client(
            base_url=base_url, headers={'Authorization': f'Bearer {token}'}
        )

    def upload(
        self, snapshot_open: SnapshotOpen, packages: list[PackagePayload]
    ) -> SnapshotAccepted:
        """Open a snapshot, upload every package in batches, then complete it.

        Returns the server's *acknowledgement*, not the diff result: the
        server enqueues the diff-and-apply rather than running it inline, so
        there are no add/update/remove counts to hand back by the time this
        returns.
        """
        snapshot_id = self._open_snapshot(snapshot_open)
        for batch_index, batch in _chunked(packages, self._batch_size):
            self._post_batch(snapshot_id, batch_index, batch)
        return self._complete(snapshot_id, len(packages))

    def close(self) -> None:
        self._client.close()

    def _open_snapshot(self, snapshot_open: SnapshotOpen) -> int:
        response = self._request_with_retry(
            '/api/ingest/snapshots', snapshot_open.model_dump(mode='json')
        )
        return SnapshotOpened.model_validate_json(response.content).snapshot_id

    def _post_batch(self, snapshot_id: int, batch_index: int, batch: list[PackagePayload]) -> None:
        body = SnapshotBatch(batch_index=batch_index, packages=batch)
        self._request_with_retry(
            f'/api/ingest/snapshots/{snapshot_id}/packages', body.model_dump(mode='json')
        )

    def _complete(self, snapshot_id: int, package_count: int) -> SnapshotAccepted:
        body = SnapshotComplete(package_count=package_count)
        response = self._request_with_retry(
            f'/api/ingest/snapshots/{snapshot_id}/complete', body.model_dump(mode='json')
        )
        return SnapshotAccepted.model_validate_json(response.content)

    def _request_with_retry(self, url: str, json_body: dict[str, object]) -> httpx.Response:
        last_error: Exception | None = None

        for attempt in range(1, self._max_retries + 1):
            try:
                response = self._client.post(url, json=json_body)
            except httpx.HTTPError as error:
                last_error = error
                logger.warning(
                    'attempt %d/%d for %s raised %s', attempt, self._max_retries, url, error
                )
            else:
                if response.status_code == _CONTRACT_REJECTED_STATUS:
                    raise SnapshotUploadError(
                        f'{url} rejected the request contract (422): {response.text}'
                    )
                if response.status_code < httpx.codes.INTERNAL_SERVER_ERROR:
                    if response.is_error:
                        # 4xx is the server's considered answer, not a blip:
                        # 403 (this token is not scoped to the root it named),
                        # 404 (the snapshot expired), 409 (the package count
                        # disagrees). Retrying cannot change any of them, and
                        # every one is an operator-fixable misconfiguration —
                        # 403 most of all — so it is raised immediately and as
                        # this module's own error type. Letting
                        # `raise_for_status()` do it instead surfaced the most
                        # common real failure as a bare `httpx.HTTPStatusError`
                        # escaping a function documented to raise
                        # `SnapshotUploadError`.
                        raise SnapshotUploadError(
                            f'{url} was rejected with {response.status_code}: {response.text}'
                        )
                    return response
                last_error = SnapshotUploadError(
                    f'{url} returned {response.status_code}: {response.text}'
                )
                logger.warning(
                    'attempt %d/%d for %s failed: %s', attempt, self._max_retries, url, last_error
                )

            if attempt < self._max_retries:
                self._sleep(self._backoff_seconds * attempt)

        raise SnapshotUploadError(
            f'{url} failed after {self._max_retries} attempts'
        ) from last_error
