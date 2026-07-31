"""Revoke every current software admin, and end every live session.

Removing an address from `ILIFU_ADMIN_EMAILS` does not, on its own, take
anyone's access away. Admin membership is re-derived by
`accounts.backends.IlifuOIDCAuthenticationBackend` at *login*, so a person who
is already signed in keeps `/admin/scan` for as long as their session lasts —
`SESSION_COOKIE_AGE`, two weeks by default. The same is true of an account
disabled in Keycloak.

This command is the other half of a revocation:

1. Empty the `ilifu-software-admin` group. Everyone still on the allow-list
   earns it back at their next sign-in, so this is a reset rather than a
   targeted removal — which is also why it needs no argument, and cannot be
   aimed at the wrong person.
2. Delete every session, *and* clear the default cache.

Step 2's second half is the part that is easy to get wrong by hand and the
main reason this exists as a command. `SESSION_ENGINE` is
`django.contrib.sessions.backends.cached_db`, whose `SessionStore.load()`
reads the cache first and trusts what it finds there, falling back to the
database only on a miss. Deleting the `django_session` rows alone therefore
signs *nobody* out until the cache entries expire by themselves.

Clearing the default cache is a `FLUSHDB` on the Redis database behind it, so
it takes everything else in there with it. Two things are:

- the cached public list, which the nightly Celery job regenerates and any
  request will rebuild;
- Celery's task results, because `CELERY_RESULT_BACKEND` is `REDIS_URL` — the
  *same* logical database as the default cache, not merely the same server.
  Nothing in this app ever reads one back (`api.py` fires
  `apply_pending_snapshot.delay(...)` and discards the handle), so today this
  costs nothing; it is recorded because it would stop being free the moment
  anything polls an `AsyncResult`.

Both are a deliberate trade: a slower first page load is worth an immediate
revocation. What is *not* in the blast radius is the part that would hurt —
ingest staging is `INGEST_REDIS_URL` (database 2) and the Celery broker is
`CELERY_BROKER_URL` (database 1), so a scan already in flight survives this.

## The standing limitation

Because this application stores no email address (see `accounts.claims`), it
cannot compute who *ought* to be an admin without a login to read claims from.
So there is no reconciliation job, and no way to revoke one person while
leaving others signed in. The full procedure is:

    1. remove the address from ILIFU_ADMIN_EMAILS
    2. redeploy, so the app reads the new value
    3. manage.py revoke_software_admins

Running this without step 1 is harmless but pointless — the removed admin
simply earns the group back the next time they sign in.
"""

from __future__ import annotations

from django.contrib.auth.models import Group
from django.contrib.sessions.models import Session
from django.core.cache import caches
from django.core.management.base import BaseCommand
from django.db import transaction

from ilifu_catalog.accounts.permissions import ADMIN_GROUP_NAME


class Command(BaseCommand):
    help = (
        'Remove every member of the ilifu-software-admin group and end all sessions, '
        'so that admin membership is re-earned from ILIFU_ADMIN_EMAILS at next sign-in. '
        'Run this after removing someone from that list and redeploying.'
    )

    def handle(self, *args: object, **options: object) -> None:
        with transaction.atomic():
            # `get_or_create`, not `get`: the group is created lazily at the
            # first login that needs it, so on a fresh database it may not
            # exist yet — and a revocation command that raises when there is
            # nothing to revoke is one nobody reaches for under pressure.
            admin_group, _ = Group.objects.get_or_create(name=ADMIN_GROUP_NAME)
            revoked = admin_group.user_set.count()
            admin_group.user_set.clear()

            sessions_ended, _ = Session.objects.all().delete()

        # Outside the transaction: the cache is not transactional, so clearing
        # it inside a block that might roll back could leave the cache empty
        # and the group intact — the harmless direction, but confusing. After
        # the commit, the two agree.
        caches['default'].clear()

        # The line an operator reads under pressure, so it matches the module
        # docstring: the clear is a FLUSHDB, and naming only the sessions
        # would misreport the blast radius.
        self.stdout.write(
            f'revoked {revoked} admin(s), ended {sessions_ended} session(s), and flushed the '
            f'default cache (sessions, the public list, and Celery task results share it; '
            f'ingest staging and the broker are untouched)'
        )
        self.stdout.write(
            'admins listed in ILIFU_ADMIN_EMAILS regain the group at their next sign-in'
        )
