"""Request-side gzip support for the ingest API.

Django compresses *responses* (`GZipMiddleware`) and does nothing at all with
a compressed *request* body — there is no built-in counterpart. But the thing
this application receives is a full snapshot of a cluster module tree, and man
page roff compresses about sevenfold: a real root measures ~29 MB of JSON and
~3.4 MB gzipped. Sending it uncompressed over a link from a cluster login node
is the single largest avoidable cost in the whole ingest path, so the
collector gzips every request and this middleware inflates it again.

Two things here are load-bearing rather than defensive housekeeping.

**The size guard has to be re-applied after inflating.** Django's
`DATA_UPLOAD_MAX_MEMORY_SIZE` check runs against `CONTENT_LENGTH`, which for a
compressed request is the size *on the wire*. A few KB of zeroes inflate to
gigabytes, so decompressing without a ceiling would turn a setting that exists
to bound memory into one that no longer does. The inflate below is incremental
and stops at the same limit, which is why it is a `decompressobj` loop rather
than a single `gzip.decompress`.

**It is scoped to the ingest endpoints and to requests that ask for it.** Every
other route is driven by a browser, and browsers do not send compressed request
bodies; widening the scope would add an inflate path nothing exercises. Leaving
requests without the header alone is what lets a collector that predates
compression keep working against a server that has it.
"""

from __future__ import annotations

import zlib
from collections.abc import Callable
from typing import Final

from django.conf import settings
from django.http import HttpRequest, HttpResponse, HttpResponseBadRequest

INGEST_PATH_PREFIX: Final = '/api/ingest/'

#: `zlib` decompresses a raw deflate stream by default. 16 + MAX_WBITS selects
#: the gzip framing (magic bytes, CRC32, length trailer) that `gzip.compress`
#: on the collector side actually produces.
_GZIP_WINDOW_BITS: Final = 16 + zlib.MAX_WBITS

_CHUNK_SIZE: Final = 256 * 1024


class RequestBodyTooLargeError(Exception):
    """Raised when a compressed body inflates past the configured ceiling."""


class GzipRequestMiddleware:
    """Inflate `Content-Encoding: gzip` request bodies on the ingest API."""

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        if self._should_decompress(request):
            try:
                body = _inflate(request.body, settings.DATA_UPLOAD_MAX_MEMORY_SIZE)
            except RequestBodyTooLargeError:
                return HttpResponse(
                    'Decompressed request body exceeds DATA_UPLOAD_MAX_MEMORY_SIZE.',
                    status=413,
                    content_type='text/plain',
                )
            except zlib.error:
                return HttpResponseBadRequest(
                    'Content-Encoding declared gzip, but the body is not a gzip stream.',
                    content_type='text/plain',
                )
            _replace_body(request, body)

        return self.get_response(request)

    @staticmethod
    def _should_decompress(request: HttpRequest) -> bool:
        return request.path.startswith(INGEST_PATH_PREFIX) and (
            request.headers.get('Content-Encoding', '').strip().lower() == 'gzip'
        )


def _inflate(compressed: bytes, limit: int) -> bytes:
    """Decompress `compressed`, refusing to produce more than `limit` bytes.

    The `max_length` argument is what makes the ceiling meaningful: it bounds
    each call's *output*, so a bomb is caught after one chunk rather than
    after zlib has already materialised gigabytes. `unconsumed_tail` then
    holds the input that call did not get to, and feeding it back is the whole
    loop — note it must be fed back in full, since it is the only remaining
    record of where the input got to.
    """
    decompressor = zlib.decompressobj(_GZIP_WINDOW_BITS)
    chunks: list[bytes] = []
    produced = 0
    remaining = compressed

    while True:
        chunk = decompressor.decompress(remaining, _CHUNK_SIZE)
        remaining = decompressor.unconsumed_tail
        if not chunk:
            break
        produced += len(chunk)
        if produced > limit:
            raise RequestBodyTooLargeError(f'inflated body exceeds {limit} bytes')
        chunks.append(chunk)

    if not decompressor.eof:
        # Input ran out mid-stream: the body was truncated in transit, or is
        # not a complete gzip member. Either way the JSON underneath it is
        # incomplete, and accepting a partial snapshot batch is worse than
        # refusing the request — a short batch would pass the contract and
        # silently under-report what the cluster has installed.
        raise zlib.error('truncated gzip stream')

    return b''.join(chunks)


def _replace_body(request: HttpRequest, body: bytes) -> None:
    """Swap the inflated bytes in as the body every later reader will see.

    `CONTENT_LENGTH` is corrected and the encoding header dropped so nothing
    downstream — Django's own form parsing, django-ninja, a future middleware
    — can conclude from the request that it still has to decompress something.
    """
    request._body = body  # noqa: SLF001  (the documented way to pre-read a body)
    request.META['CONTENT_LENGTH'] = str(len(body))
    request.META.pop('HTTP_CONTENT_ENCODING', None)
