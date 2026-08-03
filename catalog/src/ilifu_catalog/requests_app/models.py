"""Domain model for user-submitted software requests — Screen 2 of the handoff.

A `SoftwareRequest` is the record of one signed-in user's ask for software
that is not yet indexed on the cluster (see the handoff README, "Request
software (authenticated only)", and its `SoftwareRequest(user, name,
version, source_url, licence, delivery_pref, justification, status,
admin_note)" line under "Scan pipeline to implement"). It carries no notion
of *how* the ask was fulfilled beyond `catalog_package` — once the collector
scans in a package that satisfies it, a future admin action (M6) is what
links the two and sets `status` to `INSTALLED`; nothing in this model does
that linking itself.

Licence gating is a product rule, not a nicety (see CLAUDE.md): only
free/open-source software may be requested. This model deliberately carries
no field recording the requester's open-source confirmation — that
checkbox is a submission-time gate on *whether a row gets created at all*
(see `requests_app.forms.SoftwareRequestForm`'s `oss_confirmed`), not a fact
about the request itself, so there is nothing here for it to be stored as.
"""

from __future__ import annotations

from django.conf import settings
from django.db import models


class RequestStatus(models.TextChoices):
    """Where one request stands, from submission to (in)action.

    Exactly the five values the handoff README names, in the order it lists
    them.
    """

    NEW = 'new', 'New'
    ACCEPTED = 'accepted', 'Accepted'
    BUILDING = 'building', 'Building'
    INSTALLED = 'installed', 'Installed'
    DECLINED = 'declined', 'Declined'


class RequestLicence(models.TextChoices):
    """The `LICENCE` select's options, in the handoff's exact order."""

    MIT = 'mit', 'MIT'
    BSD_3_CLAUSE = 'bsd-3-clause', 'BSD-3-Clause'
    GPL_3_0 = 'gpl-3.0', 'GPL-3.0'
    APACHE_2_0 = 'apache-2.0', 'Apache-2.0'
    OTHER_OPEN = 'other-open', 'Other open licence'
    NOT_SURE = 'not-sure', 'Not sure'


class DeliveryPreference(models.TextChoices):
    """The three `PREFERRED DELIVERY` chips, in the handoff's order."""

    NO_PREFERENCE = 'any', 'No preference'
    MODULE = 'module', 'Lua module'
    CONTAINER = 'container', 'Container'


class SoftwareRequest(models.Model):
    """One user's ask for software the catalogue does not yet carry.

    `user` is never nullable and never `SET_NULL`/`CASCADE`-ambiguous: a
    request with no owner would defeat the whole point of gating this
    screen on login ("every request carries a real identity"), and the
    sidebar's per-user isolation (`requests_app.views._sidebar_requests`)
    depends on every row having exactly one.
    """

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='software_requests'
    )
    name = models.CharField(max_length=200)
    version = models.CharField(max_length=100)
    source_url = models.CharField(max_length=500)
    # NOTE: the hi-fi design's `<select>` for LICENCE carries no `selected`
    # attribute on any `<option>`, so it visually defaults to its first
    # entry (MIT) purely as an artifact of a plain, un-wired HTML control —
    # the prototype's own state object never tracks a licence value at all.
    # Defaulting a *real* request to "MIT" when nobody chose it would assert
    # something no one said; `NOT_SURE` is the honest default.
    licence = models.CharField(
        max_length=20, choices=RequestLicence.choices, default=RequestLicence.NOT_SURE
    )
    delivery_pref = models.CharField(
        max_length=10,
        choices=DeliveryPreference.choices,
        default=DeliveryPreference.NO_PREFERENCE,
    )
    justification = models.TextField(blank=True, default='')
    status = models.CharField(
        max_length=10, choices=RequestStatus.choices, default=RequestStatus.NEW
    )
    admin_note = models.TextField(blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    # When `requests_app.tasks.notify_support_of_request` got its email out
    # to SUPPORT_EMAIL. A nullable timestamp, not a state machine: NULL means
    # "support has not been told" whether the send is still pending or has
    # been given up on — retries are Celery's business, not the schema's —
    # and the admin queue's marker only asks that binary question. Stamped
    # via a queryset `.update()`, never instance `.save()`, so the task
    # cannot clobber a concurrent admin triage with a stale row.
    support_notified_at = models.DateTimeField(null=True, blank=True, default=None)
    # Nullable and `SET_NULL`, not `CASCADE`: a `SoftwareRequest` is the
    # record that someone asked, and that record must survive even if the
    # package it was eventually fulfilled by is later removed from the
    # catalogue (a bad scan, a decommissioned root).
    catalog_package = models.ForeignKey(
        'software.Package',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='fulfilled_requests',
    )

    class Meta:
        ordering = ['-created_at']
        indexes = [models.Index(fields=['user', '-created_at'])]

    def __str__(self) -> str:
        return f'{self.name} {self.version} ({self.status})'

    @property
    def source_is_web_url(self) -> bool:
        """Whether `source_url` is safe to render as a hyperlink.

        `source_url` is deliberately a plain CharField, not a URLField —
        the form invites `docker://…` and prose like "conda package" — so
        it is requester-controlled text. The notification email's HTML
        part only turns it into an anchor when it names a scheme a mail
        client should follow.
        """
        return self.source_url.lower().startswith(('http://', 'https://'))
