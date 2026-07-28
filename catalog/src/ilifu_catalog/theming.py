"""Resolve which visual theme applies to a rendered page.

Three themes ship: ``dark`` (the default — the handoff README calls it
"terminal", the design's own ``THEMES`` table keys it ``dark``), ``idia`` and
``amber``. Precedence, per the handoff, is: the authenticated user's stored
theme preference, then a theme cookie, then the default.

`resolve_theme` takes both candidates as plain arguments rather than reaching
into an `HttpRequest` itself. The preference field it reads from is owned by
the auth agent's profile model, which this module deliberately knows nothing
about — the caller (a view, a context processor) is responsible for pulling
`request.user.profile.theme` (or wherever it ends up living) and
`request.COOKIES.get(THEME_COOKIE_NAME)` and handing the two strings in. That
keeps this module composable with whatever that model turns out to be, and
keeps it a small, pure, exhaustively testable unit.
"""

from typing import Final

#: The theme applied when neither an authenticated preference nor a cookie
#: names a valid theme.
DEFAULT_THEME: Final[str] = 'dark'

#: Every theme name the CSS in `static/css/` actually implements. Anything
#: else — an old cookie from a since-retired theme, a tampered value — is
#: treated as absent rather than propagated into the template, since an
#: unrecognised `data-theme` value would silently fall through to whatever
#: `:root` happens to declare.
VALID_THEMES: Final[frozenset[str]] = frozenset({'dark', 'idia', 'amber'})

#: Name of the cookie used to remember an anonymous visitor's theme choice.
THEME_COOKIE_NAME: Final[str] = 'ilifu_theme'


def resolve_theme(user_preference: str | None, cookie_theme: str | None) -> str:
    """Return the theme name that should apply, in the documented precedence order.

    Both arguments are untrusted strings from outside this module, so either
    one being present but not a member of `VALID_THEMES` is treated the same
    as it being absent — it falls through to the next candidate rather than
    being returned as-is.
    """
    if user_preference is not None and user_preference in VALID_THEMES:
        return user_preference
    if cookie_theme is not None and cookie_theme in VALID_THEMES:
        return cookie_theme
    return DEFAULT_THEME
