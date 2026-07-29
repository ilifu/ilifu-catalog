"""Bearer-token authentication for the collector's ingest API.

The collector authenticates every ingest request with a long-lived bearer
token (`Authorization: Bearer <token>`). `models.CollectorToken` stores only
`token_hash`; this module is the other half of that guarantee — it never
sees, stores, or logs a raw token beyond the single request that carried it.

# NOTE: `CollectorToken` has no `is_active`/`revoked_at` flag — revoking a
# collector's access is done by deleting its `CollectorToken` row (or an
# admin action that does so), rather than by a soft-delete flag. A deleted
# token's hash matches nothing, so it fails exactly the same lookup path as
# a token that was never issued; that is deliberate, not an oversight, since
# a revoked token should have no residual trust left to special-case.
#
# NOTE: the lookup itself (`filter(token_hash=...)`) is an exact-match query
# against a fixed-width SHA-256 digest, not a linear scan compared byte by
# byte — there is no per-character timing signal left to leak once the
# secret has been collapsed to a digest. `CollectorToken.matches()` (backed
# by `hmac.compare_digest`) is still asserted against the row the lookup
# returns, both to make the constant-time property explicit at the call site
# a reviewer actually reads, and so a future change to the lookup (e.g.
# sharding by a hash prefix, which *would* reopen a timing question) doesn't
# silently drop it.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime

from django.http import HttpRequest
from django.utils import timezone
from ninja.security import HttpBearer

from ilifu_catalog.software.models import CollectorToken, hash_token

#: Returns the server's current time. Injected so `last_used_at` can be
#: asserted exactly in tests instead of approximately.
Clock = Callable[[], datetime]


class CollectorTokenAuth(HttpBearer):
    """Authenticates a `CollectorToken`, exposed to views as `request.auth`.

    Root-level authorisation (whether the authenticated token may write the
    specific scan root a request names) is *not* decided here — a bearer
    token is valid or it isn't, independent of which root a given request
    concerns. That check lives in `api.py`, against `request.auth.
    allowed_roots`, once the request body's declared root is known.
    """

    def __init__(self, *, clock: Clock = timezone.now) -> None:
        super().__init__()
        self._clock = clock

    def authenticate(self, request: HttpRequest, token: str) -> CollectorToken | None:
        if not token:
            return None
        candidate = CollectorToken.objects.filter(token_hash=hash_token(token)).first()
        if candidate is None or not candidate.matches(token):
            return None
        candidate.last_used_at = self._clock()
        candidate.save(update_fields=['last_used_at'])
        return candidate
