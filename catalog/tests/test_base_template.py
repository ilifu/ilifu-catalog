"""Tests for base.html — the document shell every screen extends.

Exercised through the public list, which is the only screen that renders the
shell for an anonymous visitor, so these assertions need no signed-in user
and no fixture data at all. They used to run against a temporary
`/_design-system` scaffold route; that route existed only until a real
screen rendered base.html, all four now do, and it has been removed along
with its view and template — a page of invented package counts under a
guessable URL was the last fabricated data left in the product.

The font tests at the bottom deliberately go to the filesystem rather than
the response body: the markup assertions above only prove the *URL strings*
appear, and under the suite's plain (non-manifest) staticfiles storage
`{% static %}` just concatenates, so a typo'd name or a font that is really
a saved error page renders identically and fails only in a browser.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from django.contrib.staticfiles import finders
from django.core.cache import cache
from django.test import Client

from ilifu_catalog.theming import DEFAULT_THEME, THEME_COOKIE_NAME

pytestmark = pytest.mark.django_db

SHELL_URL = '/software'


@pytest.fixture(autouse=True)
def _clear_cache() -> Iterator[None]:
    """The public list is served from a per-theme cache — see `views_public`.

    Cleared in both directions so a page one test warms cannot decide what a
    later test sees, in this module or the next run against the same Redis.
    """
    cache.clear()
    yield
    cache.clear()


def test_should_return_http_200_when_the_shell_is_rendered(api_client: Client) -> None:
    response = api_client.get(SHELL_URL)

    assert response.status_code == 200


def test_should_render_base_html_when_the_shell_is_rendered(api_client: Client) -> None:
    response = api_client.get(SHELL_URL)

    template_names = {template.name for template in response.templates if template.name}
    assert 'base.html' in template_names


def test_should_include_the_shared_app_header_when_the_shell_is_rendered(
    api_client: Client,
) -> None:
    response = api_client.get(SHELL_URL)

    assert b'ilifu' in response.content
    assert b'software' in response.content


def test_should_reference_only_locally_vendored_scripts_and_never_a_cdn(
    api_client: Client,
) -> None:
    response = api_client.get(SHELL_URL)
    body = response.content.decode()

    assert '/static/js/htmx.min.js' in body
    assert '/static/js/alpine.min.js' in body
    assert 'unpkg.com' not in body
    assert 'cdn.' not in body


def test_should_reference_only_self_hosted_fonts_and_never_google_fonts(
    api_client: Client,
) -> None:
    response = api_client.get(SHELL_URL)
    body = response.content.decode()

    assert '/static/fonts/JetBrainsMono-Regular.woff2' in body
    assert '/static/fonts/IBMPlexSans-Regular.woff2' in body
    assert 'fonts.googleapis.com' not in body
    assert 'fonts.gstatic.com' not in body


def test_should_apply_the_default_theme_when_no_cookie_is_given(api_client: Client) -> None:
    response = api_client.get(SHELL_URL)

    assert f'data-theme="{DEFAULT_THEME}"'.encode() in response.content


def test_should_apply_the_theme_from_a_previously_set_cookie(api_client: Client) -> None:
    api_client.cookies[THEME_COOKIE_NAME] = 'idia'

    response = api_client.get(SHELL_URL)

    assert b'data-theme="idia"' in response.content


def test_should_ignore_a_theme_cookie_naming_a_theme_that_is_not_shipped(
    api_client: Client,
) -> None:
    api_client.cookies[THEME_COOKIE_NAME] = 'not-a-real-theme'

    response = api_client.get(SHELL_URL)

    assert f'data-theme="{DEFAULT_THEME}"'.encode() in response.content


def test_should_resolve_every_static_asset_the_shell_references_to_a_real_file() -> None:
    """Every `{% static %}` / `url()` target must exist on the staticfiles path.

    `finders.find` is what actually resolves the name; see the module
    docstring for why the markup assertions above are not enough.
    """
    referenced = [
        'css/fonts.css',
        'css/tokens.css',
        'css/base.css',
        'css/header.css',
        'js/htmx.min.js',
        'js/alpine.min.js',
        'fonts/JetBrainsMono-Regular.woff2',
        'fonts/JetBrainsMono-Medium.woff2',
        'fonts/JetBrainsMono-Bold.woff2',
        'fonts/IBMPlexSans-Regular.woff2',
        'fonts/IBMPlexSans-Medium.woff2',
    ]

    unresolved = [name for name in referenced if finders.find(name) is None]

    assert unresolved == []


def test_should_ship_real_woff2_binaries_and_not_saved_error_pages() -> None:
    """Each font file must start with the `wOF2` magic number.

    Downloading a font from a URL that returns an HTML error page produces a
    file with the right name and extension that no browser can use; nothing
    else in this suite would notice.
    """
    font_names = [
        'fonts/JetBrainsMono-Regular.woff2',
        'fonts/JetBrainsMono-Medium.woff2',
        'fonts/JetBrainsMono-Bold.woff2',
        'fonts/IBMPlexSans-Regular.woff2',
        'fonts/IBMPlexSans-Medium.woff2',
    ]

    for name in font_names:
        located = finders.find(name)
        assert located is not None, name
        assert Path(located).read_bytes()[:4] == b'wOF2', name


def test_should_reference_each_shipped_font_file_from_a_font_face_rule() -> None:
    """`fonts.css` must declare a face for every woff2 that is shipped.

    Catches the reverse of the test above: a font vendored but never wired
    up, or an `@font-face` src renamed on one side only.
    """
    fonts_css = finders.find('css/fonts.css')
    assert fonts_css is not None
    declarations = Path(fonts_css).read_text()

    shipped = sorted(path.name for path in Path(fonts_css).parent.parent.glob('fonts/*.woff2'))
    assert shipped, 'no woff2 files found alongside fonts.css'

    unreferenced = [name for name in shipped if f'../fonts/{name}' not in declarations]

    assert unreferenced == []
