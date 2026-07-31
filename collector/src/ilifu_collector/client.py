"""Chunked upload of a full snapshot to the ingest API.

A full scan is one root: ~1400 packages carrying ~4300 man page roff
sources, too much for one request. `SnapshotClient.upload` walks the three
ingest endpoints in order — open, N package batches, complete.

Every request body is gzipped (`Content-Encoding: gzip`), because roff is what
dominates a snapshot and roff compresses about sevenfold — a real module root
measures ~29 MB of JSON and ~3.4 MB on the wire. The server inflates it in
`software.middleware.GzipRequestMiddleware`; Django has no built-in
counterpart to its response-side `GZipMiddleware`, so that middleware must be
deployed before a collector this version ever posts to it.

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

import gzip
import hashlib
import json
import logging
import time
from collections.abc import Callable, Iterator
from typing import Final
from urllib.parse import urlsplit

import httpx

from ilifu_contracts.snapshot import (
    ManPagePayload,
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

# Level 9 rather than the default 6. On the real corpus the difference is
# under 1% of the compressed size (4.88 MB against 4.92 MB for a whole module
# root) — but it costs ~0.2s per scan, against ~9s just to read the
# modulefiles, and the bytes are crossing a link from a cluster login node
# rather than a loopback. Where the CPU is free and the bandwidth is not,
# there is no argument for the cheaper setting.
_COMPRESSION_LEVEL: Final = 9

_COMPRESSED_JSON_HEADERS: Final = {
    'Content-Type': 'application/json',
    'Content-Encoding': 'gzip',
}


class SnapshotUploadError(Exception):
    """Raised when the ingest API rejects a snapshot request, or retries are exhausted."""


def _deduplicate_manpage_roff(
    packages: list[PackagePayload],
) -> tuple[list[PackagePayload], dict[str, str]]:
    """Replace each man page's roff with its digest, collecting one copy of each.

    Every version of a package carries its own full man page inventory, and
    adjacent versions ship near-identical pages: on the real cluster 6,448 man
    pages are only 3,469 distinct blobs, so 37% of the raw bytes are literal
    duplicates. Compression cannot reach them — gzip's window is 32 KB and the
    copies sit megabytes apart — which is why this runs above the compressor
    rather than being left to it. Together the two take a whole module root
    from 29 MB to 3.4 MB, and `openmpi` from 16.75 MB to 1.77 MB.

    Keyed on content, never on `(name, section)`: two versions whose
    `samtools.1` genuinely differs must stay two blobs.
    """
    blobs: dict[str, str] = {}

    def referenced(manpage: ManPagePayload) -> ManPagePayload:
        if manpage.roff is None:
            return manpage
        digest = hashlib.sha256(manpage.roff.encode()).hexdigest()
        blobs.setdefault(digest, manpage.roff)
        return ManPagePayload(name=manpage.name, section=manpage.section, roff_sha256=digest)

    deduplicated = [
        package.model_copy(
            update={
                'versions': [
                    version.model_copy(
                        update={'manpages': [referenced(page) for page in version.manpages]}
                    )
                    for version in package.versions
                ]
            }
        )
        for package in packages
    ]
    return deduplicated, blobs


def _gzip_json(json_body: dict[str, object]) -> bytes:
    """Serialise and compress a request body.

    Done once per request rather than once per attempt: the bytes cannot
    change between retries, and re-compressing a man-page-heavy batch on every
    503 would spend real time re-deriving an identical result.

    `separators` drops the whitespace `json.dumps` inserts by default, which
    httpx's own `json=` would have included. It matters less than it looks
    like it should — the compressor eliminates most of it — but a batch is
    thousands of small objects, and there is no reason to ship the padding.
    """
    payload = json.dumps(json_body, separators=(',', ':')).encode()
    return gzip.compress(payload, _COMPRESSION_LEVEL)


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


#: Hosts allowed to be reached over plaintext HTTP. The development stack is
#: Caddy on :80 and never leaves the machine, so requiring TLS there would
#: mean the documented `docker compose up` loop could not be exercised.
#: `'::1'` is the de-bracketed form `urlsplit(...).hostname` returns for
#: `http://[::1]` — a bracketed entry here would never match anything.
_PLAINTEXT_ALLOWED_HOSTS = frozenset({'localhost', '127.0.0.1', '::1'})


def require_a_safe_base_url(base_url: str) -> None:
    """Refuse a base URL that would put the token and the snapshot in the clear.

    `--api-base-url` used to be taken as an opaque string, so `http://…`
    transmitted the bearer token and an entire cluster's catalogue
    unencrypted with nothing anywhere saying so. The deployment docs use
    `https://`; nothing enforced it.

    A missing scheme is refused for the same reason rather than guessed at:
    httpx would treat `catalog.example.ac.za` as a relative URL and produce a
    failure that names neither the scheme nor the cause.

    Skipped entirely when the caller injects its own `httpx.Client` — that is
    the seam the test suite and any embedding code use, and someone supplying
    a transport has already made this decision themselves.
    """
    try:
        # `urlsplit` itself raises `ValueError` on some inputs (an unclosed
        # IPv6 bracket, a netloc failing its NFKC safety check), and this
        # module promises every failure leaves it as a `SnapshotUploadError`
        # — `cli.py`'s pre-scan check catches nothing else.
        parsed = urlsplit(base_url)
        hostname = parsed.hostname
    except ValueError as error:
        raise SnapshotUploadError(
            f'refusing to upload to {base_url!r}: not a parseable URL ({error})'
        ) from error
    # The hostname check must come before the scheme tests: `https://` and
    # `https:///api` carry the safe scheme and no host at all, and httpx
    # would only refuse them after the whole cluster had been scanned.
    if hostname:
        if parsed.scheme == 'https':
            return
        if parsed.scheme == 'http' and hostname in _PLAINTEXT_ALLOWED_HOSTS:
            return
    raise SnapshotUploadError(
        f'refusing to upload to {base_url!r}: --api-base-url must be https '
        f'to a named host, or http to localhost for development. Sending it '
        f'in the clear would expose the collector token and the whole snapshot.'
    )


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
        if client is None:
            require_a_safe_base_url(base_url)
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
        packages, blobs = _deduplicate_manpage_roff(batch)
        body = SnapshotBatch(batch_index=batch_index, packages=packages, blobs=blobs)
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
        body = _gzip_json(json_body)

        for attempt in range(1, self._max_retries + 1):
            try:
                response = self._client.post(url, content=body, headers=_COMPRESSED_JSON_HEADERS)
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
                if response.is_redirect:
                    # `httpx.Response.is_error` covers 4xx and 5xx only, so a
                    # 3xx used to fall through both branches below and return
                    # as success. `_post_batch` discards its response, so an
                    # `http://` base URL against a server that redirects to
                    # `https://` uploaded *nothing* for every batch and first
                    # surfaced at `/complete` as a package-count mismatch —
                    # a message naming neither redirects nor the scheme.
                    #
                    # Not followed, and not retried: this client deliberately
                    # leaves `follow_redirects` off so the Authorization
                    # header cannot be replayed to a redirect target, and a
                    # redirect is a settled answer about configuration rather
                    # than a transient failure.
                    raise SnapshotUploadError(
                        f'{url} answered with a redirect to '
                        f'{response.headers.get("location", "an unnamed location")!r} '
                        f'({response.status_code}). Redirects are not followed, so the '
                        f'upload would silently do nothing; point --api-base-url at the '
                        f'final URL instead.'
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
