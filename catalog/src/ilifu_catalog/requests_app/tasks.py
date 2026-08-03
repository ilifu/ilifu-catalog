"""The support notification, off the request cycle.

`views._save_and_notify` saves the `SoftwareRequest` row and enqueues this
task; the row is the record of truth and this email is best-effort delivery
of the news. That split is the whole design: the requester's submit never
waits on SMTP and never fails because of it — a relay outage surfaces as
the admin queue's "support not notified" marker (`support_notified_at`
still NULL) instead of a 500 on a request that was in fact saved.

Retry policy: three retries at a fixed sixty seconds — four attempts over
roughly three minutes covers a relay blip without pretending to be a mail
queue. Exhaustion logs ERROR and returns rather than raising: by the time
the budget is spent there is no requester left to hand an error to, and a
FAILURE state in a result backend nobody polls helps nobody. (Under
`CELERY_TASK_ALWAYS_EAGER` the *retry* path does raise `Retry` straight
back into the submitting request — the view's guarded enqueue is what
absorbs it; see `views._save_and_notify`.)
"""

from __future__ import annotations

import logging

from django.core.mail import EmailMultiAlternatives
from django.template.loader import render_to_string
from django.utils import timezone

from ilifu_catalog.celery import app
from ilifu_catalog.support import support_email

from .models import SoftwareRequest

logger = logging.getLogger(__name__)


# Bound to `ilifu_catalog.celery.app` explicitly rather than `@shared_task`,
# for the reason spelled out at `software.tasks.apply_pending_snapshot`; the
# `type: ignore` is the same celery-ships-no-py.typed caveat as there.
@app.task(  # type: ignore[untyped-decorator]
    name='ilifu_catalog.requests_app.notify_support_of_request',
    bind=True,
    max_retries=3,
    default_retry_delay=60,
)
def notify_support_of_request(self, request_id: int) -> None:  # type: ignore[no-untyped-def]
    """Email SUPPORT_EMAIL that `request_id` landed, and stamp the row.

    Logs and returns — rather than raising — when the row no longer exists:
    by the time this runs there is no HTTP requester left to hand an error
    back to, and a retry can never make a deleted row reappear.

    The requester is named by `get_username()` — Keycloak's
    `preferred_username` — explicitly rather than by interpolating the user
    object and relying on `User.__str__` to be the same thing. It has
    silently been the OIDC subject UUID before.

    There is deliberately no reply-to address: this application stores none
    (see `accounts.claims`), so the last line says where to look the
    username up instead of implying support can just hit reply.
    """
    software_request = SoftwareRequest.objects.select_related('user').filter(pk=request_id).first()
    if software_request is None:
        logger.error('request %s no longer exists; support was never notified', request_id)
        return
    # A redelivered message (worker restart mid-task, a retry whose first
    # delivery did complete) must not become a duplicate email in support's
    # inbox or a fresher stamp over the real send time — the same
    # running-twice posture `software.tasks.apply_pending_snapshot` takes.
    if software_request.support_notified_at is not None:
        return

    username = software_request.user.get_username()
    # Both parts render from templates/email/ inside the `try`, so a broken
    # template takes the same retry-then-give-up road as a broken relay
    # instead of crashing the delivery with no log line. The text part is the
    # canonical copy; the HTML part renders the same facts, nothing more.
    context = {'software_request': software_request, 'username': username}
    try:
        message = EmailMultiAlternatives(
            subject=(
                f'[ilifu software] request: {software_request.name} {software_request.version}'
            ),
            body=render_to_string('email/software_request_notification.txt', context),
            from_email=None,
            to=[support_email()],
        )
        message.attach_alternative(
            render_to_string('email/software_request_notification.html', context),
            'text/html',
        )
        message.send()
    except Exception as exc:
        # Give up *before* calling retry once the budget is spent: on
        # exhaustion `Task.retry(exc=...)` re-raises the original exception
        # rather than `MaxRetriesExceededError`, so "catch the exhaustion
        # error" is a branch that never runs. Counting attempts ourselves is
        # the version with no such trapdoor.
        if self.request.retries >= self.max_retries:
            logger.error(
                'support was never notified of request %s after %s attempts: %s '
                '(it shows as un-notified on the admin queue)',
                request_id,
                self.request.retries + 1,
                exc,
            )
            return
        raise self.retry(exc=exc) from exc

    # A queryset update, not instance `.save()`: an admin may have triaged
    # the request while the email was in flight, and this task must not
    # write its stale copy of those fields back over theirs. The isnull
    # filter keeps the *first* send's timestamp if two deliveries of one
    # message ever race past the check above.
    SoftwareRequest.objects.filter(pk=request_id, support_notified_at__isnull=True).update(
        support_notified_at=timezone.now()
    )
