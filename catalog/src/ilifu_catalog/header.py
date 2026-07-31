"""Context for the parts of the app header that are not the same for everyone.

The handoff specifies the header's nav row exactly — `request software`,
`docs`, `support`, then the avatar and username — so that row stays fixed and
identical for every signed-in user. Everything that varies by *who you are*
hangs off the account menu instead: the theme you have chosen, the admin
screen if you can reach it, and signing out.

That split is the reason this module exists rather than each screen assembling
the pieces itself. A fourth screen that forgot one of them would either hide
the admin screen from an admin or advertise it to everyone, and either way the
page still renders — which is exactly how `UserProfile.theme` came to be read
by every screen and written by none.

Composition only: `theming` still owns what a theme is, `accounts.permissions`
still owns who counts as an admin. Neither knows about the header.
"""

from __future__ import annotations

from django.http import HttpRequest

from ilifu_catalog.accounts.permissions import admin_nav_links
from ilifu_catalog.theming import theme_choices, theme_for_request


def header_display_name(request: HttpRequest) -> str:
    """What to call the signed-in user in the header.

    Their name, from Keycloak's `given_name`/`family_name`, falling back to the
    username. Two reasons it is not simply the username:

    - the realm's `preferred_username` is a bare first name (`jeremy`), which
      is strictly less informative than `Jeremy Smith`;
    - Keycloak permits email-shaped usernames, and on a realm that used them
      the header would print the one thing this application deliberately never
      stores — see `accounts.claims`.

    The fallback matters for a break-glass `createsuperuser` account, which has
    no name claims at all and would otherwise render a blank space where a
    person's name belongs.

    The `is_authenticated` check is not decoration: `AnonymousUser` implements
    `get_username` but *not* `get_full_name`, so this function would raise for
    an anonymous request. Every current call site sits behind a login gate,
    but `views_public.software_route` dispatches on authentication state, so
    an anonymous caller is one refactor away.
    """
    user = request.user
    if not user.is_authenticated:
        return ''
    return user.get_full_name() or user.get_username()


def signed_in_header_context(request: HttpRequest) -> dict[str, object]:
    """The account menu's context for `partials/app_header.html`.

    `get_full_path`, not `path`: a theme chosen from a filtered view returns
    to that view's query string rather than dropping it.

    # NOTE: on the catalog screen that is the URL *as the page was loaded*,
    # not the state htmx has since pushed. The header renders only on a full
    # page load — neither `results_response.html` nor `detail_response.html`
    # includes it or swaps it out of band — so someone who searches, picks a
    # package and then changes theme lands back where they started. Reading
    # the return path from `window.location` on submit would fix it; left as
    # is because the alternative is the header's only piece of JavaScript,
    # and this is a preference change, not navigation.
    """
    return {
        'header_themes': theme_choices(theme_for_request(request)),
        'header_return_to': request.get_full_path(),
        'header_admin_links': admin_nav_links(request),
    }
