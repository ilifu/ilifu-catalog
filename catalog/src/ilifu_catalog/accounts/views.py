"""The one thing a signed-in user can change about themselves: their theme.

Three themes have shipped since M0 and `theming.resolve_theme` has always
read `UserProfile.theme` as its highest-precedence input — but nothing wrote
it, so it was the single shipped feature no user could reach. This is the
write path. `theming` stays the sole owner of what a valid theme *is*; this
module imports `VALID_THEMES` rather than restating the list, so a fourth
theme becomes selectable by shipping its CSS and nothing else.

Signed-in users only, and not because writing a row needs a login: the
anonymous public list is rendered once and cached per theme for *every*
visitor (see `views_public`), so a per-visitor preference must never reach
it. The header offers no control there for the same reason.
"""

from __future__ import annotations

from django.http import HttpRequest, HttpResponse, HttpResponseRedirect
from django.shortcuts import resolve_url
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from ilifu_catalog.accounts.permissions import login_required
from ilifu_catalog.software.views_catalog import CATALOG_ROUTE
from ilifu_catalog.theming import VALID_THEMES

#: Form field carrying the page to come back to, so the choice does not
#: bounce the user off whatever they were looking at.
RETURN_FIELD = 'next'
THEME_FIELD = 'theme'


@login_required
@require_POST
def set_theme(request: HttpRequest) -> HttpResponse:
    """Store the posted theme and return to the page it was chosen on.

    An unrecognised theme is ignored rather than rejected. The value arrives
    from a form and a stale one is entirely possible — a tab left open across
    a deploy that retired a theme — and there is nothing useful to say about
    it: the user's stored theme simply stays as it was. Storing it instead
    would be the harmful outcome, because an unknown `data-theme` falls
    through to whatever `:root` happens to declare, giving that user a
    permanently wrong render that no later page load corrects.
    `theming.resolve_theme` guards the read path against exactly this; this
    is the same guard on the write path.
    """
    chosen = request.POST.get(THEME_FIELD, '')
    if chosen in VALID_THEMES:
        profile = request.user.profile  # type: ignore[union-attr]
        profile.theme = chosen
        profile.save(update_fields=[THEME_FIELD])

    return HttpResponseRedirect(_safe_return_url(request))


def _safe_return_url(request: HttpRequest) -> str:
    """The posted return page, or the catalog if it is missing or not ours.

    `next` is attacker-supplied by definition — it comes off a form — so it
    is checked against this host before being used, even though the only
    thing that writes it is our own header template.
    """
    candidate = request.POST.get(RETURN_FIELD, '')
    if candidate and url_has_allowed_host_and_scheme(
        candidate, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        return candidate
    return str(resolve_url(CATALOG_ROUTE))
