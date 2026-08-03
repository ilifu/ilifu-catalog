"""Resolve which visual theme applies to a rendered page.

Three themes shipped with the handoff: ``dark`` (the handoff README calls it
"terminal", the design's own ``THEMES`` table keys it ``dark``), ``idia`` —
now the default — and ``amber``. Precedence, per the handoff, is: the
authenticated user's stored theme preference, then a theme cookie, then the
default. A stored preference of ``''`` means "never explicitly chose" and
falls through like any other non-member of `VALID_THEMES`, which is what
lets the default change without editing anybody's row.

`resolve_theme` takes both candidates as plain arguments rather than reaching
into an `HttpRequest` itself. The preference field it reads from is owned by
the auth agent's profile model, which this module deliberately knows nothing
about. That keeps `resolve_theme` a small, pure, exhaustively testable unit.

`theme_for_request` is the one adapter every authenticated screen calls
instead of assembling those two arguments itself. It exists because every
screen had been passing a literal `None` for the stored preference: the
`accounts.UserProfile.theme` column was written by a migration, defaulted per
user by a signal, documented as the highest-precedence input here — and read
by nothing, so setting it changed no pixel anywhere. It still reaches the
profile by duck typing (`getattr`), not by importing the model, so the
decoupling the paragraph above describes survives.

The anonymous public list stays on `resolve_theme(None, cookie)`: it has no
user to have a preference, and its rendered HTML is cached per theme for
every visitor (see `views_public`), so a per-visitor input must not reach it.
"""

from dataclasses import dataclass
from typing import Final

from django.http import HttpRequest

#: The theme applied when neither an authenticated preference nor a cookie
#: names a valid theme.
DEFAULT_THEME: Final[str] = 'idia'

#: Every theme name the CSS in `static/css/` actually implements. Anything
#: else — an old cookie from a since-retired theme, a tampered value — is
#: treated as absent rather than propagated into the template, since an
#: unrecognised `data-theme` value would silently fall through to whatever
#: `:root` happens to declare.
VALID_THEMES: Final[frozenset[str]] = frozenset(
    {
        'dark',
        'idia',
        'amber',
        'dracula',
        'tokyo-night',
        'one-dark-pro',
        'github-dark',
        'github-light',
        'synthwave-84',
        'monokai-pro',
        'catppuccin',
        'atom-one-light',
        'ayu-light',
    }
)

#: Name of the cookie used to remember an anonymous visitor's theme choice.
THEME_COOKIE_NAME: Final[str] = 'ilifu_theme'

#: What each theme is called in the account menu. The keys are exactly
#: `VALID_THEMES` and a test holds them to that, so a theme cannot ship its
#: CSS and then be unselectable for want of a label. `dark` reads "terminal"
#: because that is what the handoff calls it — the key is a historical name
#: the user never sees.
THEME_LABELS: Final[dict[str, str]] = {
    'dark': 'terminal',
    'idia': 'idia',
    'amber': 'amber',
    'dracula': 'dracula',
    'tokyo-night': 'tokyo night',
    'one-dark-pro': 'one dark pro',
    'github-dark': 'github dark',
    'github-light': 'github light',
    'synthwave-84': "synthwave '84",
    'monokai-pro': 'monokai pro',
    'catppuccin': 'catppuccin',
    'atom-one-light': 'atom one light',
    'ayu-light': 'ayu light',
}

#: The menu's order. Explicit rather than `VALID_THEMES`' iteration order,
#: which is a frozenset's and therefore arbitrary — a menu that reordered
#: itself between requests would be its own bug. The default leads, then
#: the other light themes, then the dark ones.
THEME_ORDER: Final[tuple[str, ...]] = (
    'idia',
    'github-light',
    'atom-one-light',
    'ayu-light',
    'dark',
    'amber',
    'dracula',
    'tokyo-night',
    'one-dark-pro',
    'github-dark',
    'monokai-pro',
    'synthwave-84',
    'catppuccin',
)


@dataclass(frozen=True)
class ThemeChoice:
    """One row of the header's theme menu."""

    name: str
    label: str
    active: bool


def theme_choices(active_theme: str) -> tuple[ThemeChoice, ...]:
    """Every selectable theme, in menu order, with `active_theme` marked.

    Takes the resolved theme rather than a request: which theme is *in
    effect* is `theme_for_request`'s answer, and this only has to render it.
    """
    return tuple(
        ThemeChoice(name=name, label=THEME_LABELS[name], active=name == active_theme)
        for name in THEME_ORDER
    )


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


def theme_for_request(request: HttpRequest) -> str:
    """The theme for `request`: stored preference, then cookie, then default.

    The adapter described in the module docstring. Every authenticated screen
    calls this rather than building `resolve_theme`'s two arguments itself,
    so none of them can quietly go back to ignoring the stored preference.
    """
    return resolve_theme(_stored_preference(request), request.COOKIES.get(THEME_COOKIE_NAME))


def _stored_preference(request: HttpRequest) -> str | None:
    """`request.user`'s saved theme, or `None` if there isn't one to read.

    Reached by `getattr` rather than by importing `accounts.UserProfile`:
    this module is deliberately ignorant of where the preference is stored
    (see the module docstring). The `getattr` default also covers the two
    ways there can be no profile — an `AnonymousUser`, which has no such
    attribute at all, and a `User` row predating the creation signal, whose
    reverse one-to-one raises a `RelatedObjectDoesNotExist` that Django makes
    a subclass of `AttributeError` precisely so this works.
    """
    user = getattr(request, 'user', None)
    if user is None or not user.is_authenticated:
        return None
    stored: str | None = getattr(getattr(user, 'profile', None), 'theme', None)
    return stored
