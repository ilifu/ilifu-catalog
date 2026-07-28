"""The raw roff source behind a rendered man page.

The catalog screen's man reader offers `view raw roff ↗` because the rendered
HTML is a *derived* artefact: mandoc drops what it cannot format and `nh3`
drops what is not on its allowlist, so the roff the collector shipped is the
only complete record of what is actually installed on the cluster. Making it
reachable is what lets someone check the reader against the source instead of
trusting it.

Its own module rather than `views_catalog`, which owns a screen: this serves
one stored document and holds no screen state at all.

Two properties matter more than the four lines of code:

* It is `login_required`, exactly like everything else on the catalog screen.
  Man page contents are documentation for installed software and the handoff
  is explicit that anonymous visitors get names only — a route that leaked
  the text would quietly undo the public list's whole reason for existing.
* It is served as `text/plain` and never as markup. Roff source is untrusted
  content from cluster storage; `SecurityMiddleware` adds `nosniff` (Django's
  `SECURE_CONTENT_TYPE_NOSNIFF` defaults to on and no settings module here
  turns it off), so a browser cannot be talked into parsing it as HTML by a
  page that begins with a `<`.
"""

from __future__ import annotations

from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404

from ilifu_catalog.accounts.permissions import login_required
from ilifu_catalog.software.detail_panels import raw_roff_filename
from ilifu_catalog.software.models import ManPage


@login_required
def manpage_raw(request: HttpRequest, manpage_id: int) -> HttpResponse:
    """`ManPage.roff_source`, verbatim, as plain text."""
    manpage = get_object_or_404(
        ManPage.objects.only('name', 'section', 'roff_source'), pk=manpage_id
    )
    response = HttpResponse(manpage.roff_source, content_type='text/plain; charset=utf-8')
    # `inline`, not `attachment`: the point is to read it next to the rendered
    # page, not to collect a file. The filename is still sanitised — it comes
    # off cluster storage and is going into a response header.
    filename = raw_roff_filename(manpage.name, manpage.section)
    response['Content-Disposition'] = f'inline; filename="{filename}"'
    return response
