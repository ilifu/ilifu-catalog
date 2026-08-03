"""Tests for theme resolution, and for the colour tokens the themes select.

The contrast test at the bottom is here rather than beside a screen's
tests because the property it protects belongs to `tokens.css` itself:
text drawn on the `--code` surface has to stay legible in every theme,
and `idia` — where `--code` and `--fg` are the same navy — is the only
one where getting it wrong is invisible to anybody developing in the
default theme.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from django.contrib.staticfiles import finders

from ilifu_catalog.accounts.permissions import ADMIN_GROUP_NAME
from ilifu_catalog.theming import (
    DEFAULT_THEME,
    THEME_COOKIE_NAME,
    THEME_LABELS,
    THEME_ORDER,
    VALID_THEMES,
    resolve_theme,
    theme_for_request,
)


def test_should_expose_every_shipped_theme_as_valid() -> None:
    assert (
        frozenset(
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
                'monokai',
                'catppuccin',
                'atom-one-light',
                'ayu-light',
            }
        )
        == VALID_THEMES
    )


def test_should_default_to_the_idia_theme() -> None:
    assert DEFAULT_THEME == 'idia'
    assert DEFAULT_THEME in VALID_THEMES


def test_should_keep_the_model_choices_equal_to_the_valid_themes() -> None:
    """`accounts.Theme` documents itself as matching `VALID_THEMES` exactly.

    Nothing else holds it to that: the write path is
    `profile.save(update_fields=['theme'])`, which never runs model
    validation, so a drifted choices list stays invisible until someone
    opens the Django admin.
    """
    from ilifu_catalog.accounts.models import Theme

    assert set(Theme.values) == VALID_THEMES


def test_should_leave_data_theme_empty_when_a_view_forgets_to_pass_a_theme() -> None:
    """`base.html` must not carry its own copy of the default theme.

    An empty `data-theme` matches no `[data-theme=…]` block, so the CSS
    `:root` default — the one copy `tokens.css` keeps aligned with
    `DEFAULT_THEME` — applies. A literal fallback in the template was a
    third copy of the default, drifting silently on the next change.
    """
    from django.template.loader import render_to_string

    html = render_to_string('base.html', {})

    assert 'data-theme=""' in html


def test_should_label_and_order_exactly_the_valid_themes() -> None:
    """`THEME_LABELS`' docstring promises this test; `THEME_ORDER` gets the
    same guard because a stray entry there renders a menu item whose theme
    has no CSS block — a click that silently changes nothing."""
    assert set(THEME_LABELS) == VALID_THEMES
    assert set(THEME_ORDER) == VALID_THEMES
    assert len(THEME_ORDER) == len(VALID_THEMES)


def test_should_fall_through_to_the_default_when_the_stored_preference_is_unset() -> None:
    # A profile row that never saw the theme menu stores '' — "no explicit
    # choice" — and must track DEFAULT_THEME rather than pin the default
    # that happened to reign when the row was created.
    assert resolve_theme('', None) == DEFAULT_THEME


def test_should_name_the_theme_cookie() -> None:
    assert THEME_COOKIE_NAME == 'ilifu_theme'


def test_should_return_user_preference_when_it_is_a_valid_theme() -> None:
    assert resolve_theme('idia', 'amber') == 'idia'


def test_should_return_cookie_theme_when_user_preference_is_absent() -> None:
    assert resolve_theme(None, 'amber') == 'amber'


def test_should_return_default_theme_when_neither_preference_nor_cookie_is_set() -> None:
    assert resolve_theme(None, None) == DEFAULT_THEME


def test_should_fall_back_to_cookie_when_user_preference_is_not_a_valid_theme() -> None:
    assert resolve_theme('not-a-theme', 'idia') == 'idia'


def test_should_fall_back_to_default_when_cookie_is_not_a_valid_theme_either() -> None:
    assert resolve_theme('not-a-theme', 'also-not-a-theme') == DEFAULT_THEME


def test_should_fall_back_to_default_when_user_preference_is_invalid_and_cookie_is_absent() -> None:
    assert resolve_theme('not-a-theme', None) == DEFAULT_THEME


def test_should_prefer_user_preference_over_cookie_when_both_are_valid_and_differ() -> None:
    assert resolve_theme('amber', 'idia') == 'amber'


# --------------------------------------------------------------------------
# colour tokens
# --------------------------------------------------------------------------

#: WCAG 2.1 AA for body text. The log this guards is 10.5px.
_AA_NORMAL_TEXT = 4.5

#: Every token the admin watcher log draws text with, all of which sit on
#: `--code`. The design specifies four foregrounds for that one block (see
#: the handoff README, "WATCHER"), which is why the `--on-code*` family
#: exists at all — see the comment at the top of tokens.css.
_ON_CODE_TOKENS = ('--on-code', '--on-code-accent', '--on-code-warn', '--on-code-dim')

#: The two body-text tokens the stylesheets draw small meta text with, and
#: every surface they are drawn on: `--dim` alone appears 66 times across
#: the screens' stylesheets, at 10–11.5px, on all three surfaces.
_META_TEXT_TOKENS = ('--dim', '--fg2')
_SURFACE_TOKENS = ('--bg', '--panel', '--panel2')


def _theme_tokens() -> dict[str, dict[str, str]]:
    """`{theme: {token: '#rrggbb'}}`, parsed out of the shipped tokens.css."""
    located = finders.find('css/tokens.css')
    assert located is not None
    stylesheet = Path(located).read_text()

    blocks = re.findall(r"\[data-theme='([\w-]+)'\]\s*\{([^}]*)\}", stylesheet)
    return {
        theme: dict(re.findall(r'(--[\w-]+):\s*(#[0-9a-f]{6});', body)) for theme, body in blocks
    }


def _relative_luminance(colour: str) -> float:
    channels = [int(colour.lstrip('#')[index : index + 2], 16) / 255 for index in (0, 2, 4)]
    linear = [
        channel / 12.92 if channel <= 0.04045 else ((channel + 0.055) / 1.055) ** 2.4
        for channel in channels
    ]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def _contrast(foreground: str, background: str) -> float:
    luminances = sorted((_relative_luminance(foreground), _relative_luminance(background)))
    return (luminances[1] + 0.05) / (luminances[0] + 0.05)


def test_should_define_every_shipped_theme_as_its_own_token_block() -> None:
    assert set(_theme_tokens()) == VALID_THEMES


def test_should_constrain_the_root_default_so_an_explicit_theme_always_wins() -> None:
    """The default block must not use a bare `:root` selector.

    Bare `:root` ties with every `[data-theme=…]` block on specificity
    (0,1,0), so source order decides — and any theme block written *above*
    the default block silently loses to it. That is exactly how `dark`
    rendered idia after the default moved: `dark` was the one block sitting
    before `:root`. Constraining the default to a missing or empty
    `data-theme` makes block order irrelevant.
    """
    located = finders.find('css/tokens.css')
    assert located is not None
    stylesheet = Path(located).read_text()

    root_selectors = [
        line.strip() for line in stylesheet.splitlines() if line.strip().startswith(':root')
    ]
    assert root_selectors, 'the default block must still anchor on :root'
    for selector in root_selectors:
        assert selector.startswith((':root:not([data-theme])', ":root[data-theme='']")), (
            f'unconstrained :root selector: {selector!r}'
        )


@pytest.mark.parametrize('theme', sorted(VALID_THEMES))
def test_should_define_the_full_token_set_when_a_theme_ships_a_block(theme: str) -> None:
    """Every block defines exactly the twenty tokens the default block does.

    A token missing from a block is not an error anywhere else: it falls
    through to `:root`, which carries the *light* `idia` values — so a
    dark theme that omits, say, `--panel` paints near-white into a dark
    UI. Before `idia` became the default the fallthrough was dark-on-dark
    and usually invisible, which is why nothing else catches this.
    """
    tokens = _theme_tokens()
    assert len(tokens[DEFAULT_THEME]) == 20

    assert set(tokens[theme]) == set(tokens[DEFAULT_THEME])


@pytest.mark.parametrize('theme', sorted(VALID_THEMES))
@pytest.mark.parametrize('token', _ON_CODE_TOKENS)
def test_should_pass_aa_contrast_on_the_code_surface_when_a_theme_draws_log_text(
    theme: str, token: str
) -> None:
    """Every `--on-code*` token must be legible on that theme's `--code`.

    The plain `--dim`/`--fg2`/`--accent`/`--warn` do not: in `idia` they
    measure 2.45:1, 1.51:1, 2.60:1 and 2.14:1 against `--code`, which is why
    nothing on a code surface is allowed to use them.
    """
    tokens = _theme_tokens()[theme]

    ratio = _contrast(tokens[token], tokens['--code'])

    assert ratio >= _AA_NORMAL_TEXT, f'{theme} {token} is {ratio:.2f}:1 on --code'


@pytest.mark.parametrize('theme', sorted(VALID_THEMES))
@pytest.mark.parametrize('token', _META_TEXT_TOKENS)
@pytest.mark.parametrize('surface', _SURFACE_TOKENS)
def test_should_pass_aa_contrast_on_every_surface_when_a_theme_draws_meta_text(
    theme: str, token: str, surface: str
) -> None:
    """`--dim` and `--fg2` must be legible on every surface they sit on.

    Editor palettes tune their comment colour for large code text, not for
    10px meta text — reused verbatim as `--dim`, six of the ten measured
    2.3–3.6:1, and even the original `idia`/`amber` values sat just under
    the line on `--panel`. Guarded against all three surfaces because the
    screens really do draw both tokens on all three.
    """
    tokens = _theme_tokens()[theme]

    ratio = _contrast(tokens[token], tokens[surface])

    assert ratio >= _AA_NORMAL_TEXT, f'{theme} {token} is {ratio:.2f}:1 on {surface}'


# --------------------------------------------------------------------------
# the stored preference, end to end
# --------------------------------------------------------------------------

#: Every screen that renders for a signed-in user, and so every screen that
#: must honour `UserProfile.theme`. The public list is deliberately absent:
#: it only ever serves anonymous visitors and its HTML is cached per theme
#: for all of them, so a per-visitor preference must not reach it.
AUTHENTICATED_SCREENS = ('/', '/request', '/admin/scan')


@pytest.mark.django_db
def test_should_return_none_for_a_stored_preference_when_the_visitor_is_anonymous() -> None:
    from django.contrib.auth.models import AnonymousUser
    from django.test import RequestFactory

    request = RequestFactory().get('/')
    request.user = AnonymousUser()  # type: ignore[attr-defined]

    assert theme_for_request(request) == DEFAULT_THEME


@pytest.mark.django_db
def test_should_fall_back_to_the_cookie_when_a_signed_in_user_has_no_stored_preference() -> None:
    """A `User` row predating the profile-creating signal has no profile at all."""
    from django.contrib.auth.models import User
    from django.test import RequestFactory

    from ilifu_catalog.accounts.models import UserProfile

    user = User.objects.create_user(username='p.legacy', password='irrelevant')
    UserProfile.objects.filter(user=user).delete()
    request = RequestFactory().get('/')
    request.user = User.objects.get(pk=user.pk)  # type: ignore[attr-defined]
    request.COOKIES[THEME_COOKIE_NAME] = 'idia'

    assert theme_for_request(request) == 'idia'


@pytest.mark.django_db
@pytest.mark.parametrize('url', AUTHENTICATED_SCREENS)
def test_should_apply_the_stored_theme_preference_when_a_signed_in_user_loads_a_screen(
    url: str,
) -> None:
    """`UserProfile.theme` is the highest-precedence input, on every screen.

    Every authenticated screen used to pass a literal `None` for the stored
    preference, so the column was written, defaulted and documented — and
    read by nothing. Parametrised over the screens so a fourth one cannot be
    added that silently ignores it again.
    """
    from django.contrib.auth.models import Group, User
    from django.test import Client

    user = User.objects.create_user(username='t.themed', password='irrelevant')
    user.groups.add(Group.objects.get_or_create(name=ADMIN_GROUP_NAME)[0])
    user.profile.theme = 'amber'
    user.profile.save(update_fields=['theme'])
    signed_in = Client()
    signed_in.force_login(user)

    response = signed_in.get(url)

    assert response.status_code == 200
    assert b'data-theme="amber"' in response.content


@pytest.mark.django_db
@pytest.mark.parametrize('url', AUTHENTICATED_SCREENS)
def test_should_prefer_the_stored_preference_over_a_theme_cookie_on_every_screen(url: str) -> None:
    from django.contrib.auth.models import Group, User
    from django.test import Client

    user = User.objects.create_user(username='t.themed2', password='irrelevant')
    user.groups.add(Group.objects.get_or_create(name=ADMIN_GROUP_NAME)[0])
    user.profile.theme = 'amber'
    user.profile.save(update_fields=['theme'])
    signed_in = Client()
    signed_in.force_login(user)
    signed_in.cookies[THEME_COOKIE_NAME] = 'idia'

    response = signed_in.get(url)

    assert b'data-theme="amber"' in response.content
