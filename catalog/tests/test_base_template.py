"""Tests for base.html, exercised through the temporary design-system scaffold route.

# NOTE: `/_design-system` and its view/template are scaffolding for this
# milestone only — see the NOTE at their definitions in views.py and
# templates/scaffold_design_system_demo.html. This test module should be
# deleted alongside them once a real screen renders base.html instead.
"""

from django.test import Client

from ilifu_catalog.theming import DEFAULT_THEME, THEME_COOKIE_NAME


def test_should_return_http_200_when_the_scaffold_route_is_requested(api_client: Client) -> None:
    response = api_client.get('/_design-system')

    assert response.status_code == 200


def test_should_render_base_html_when_the_scaffold_route_is_requested(api_client: Client) -> None:
    response = api_client.get('/_design-system')

    template_names = {template.name for template in response.templates if template.name}
    assert 'base.html' in template_names


def test_should_include_the_shared_app_header_when_the_scaffold_route_is_requested(
    api_client: Client,
) -> None:
    response = api_client.get('/_design-system')

    assert b'ilifu' in response.content
    assert b'software' in response.content


def test_should_reference_only_locally_vendored_scripts_and_never_a_cdn(
    api_client: Client,
) -> None:
    response = api_client.get('/_design-system')
    body = response.content.decode()

    assert '/static/js/htmx.min.js' in body
    assert '/static/js/alpine.min.js' in body
    assert 'unpkg.com' not in body
    assert 'cdn.' not in body


def test_should_reference_only_self_hosted_fonts_and_never_google_fonts(
    api_client: Client,
) -> None:
    response = api_client.get('/_design-system')
    body = response.content.decode()

    assert '/static/fonts/JetBrainsMono-Regular.woff2' in body
    assert '/static/fonts/IBMPlexSans-Regular.woff2' in body
    assert 'fonts.googleapis.com' not in body
    assert 'fonts.gstatic.com' not in body


def test_should_apply_the_default_theme_when_no_cookie_or_query_param_is_given(
    api_client: Client,
) -> None:
    response = api_client.get('/_design-system')

    assert f'data-theme="{DEFAULT_THEME}"'.encode() in response.content


def test_should_apply_the_theme_named_by_the_query_param(api_client: Client) -> None:
    response = api_client.get('/_design-system', {'theme': 'idia'})

    assert b'data-theme="idia"' in response.content


def test_should_set_the_theme_cookie_when_a_valid_theme_query_param_is_given(
    api_client: Client,
) -> None:
    response = api_client.get('/_design-system', {'theme': 'amber'})

    assert response.cookies[THEME_COOKIE_NAME].value == 'amber'


def test_should_ignore_an_invalid_theme_query_param(api_client: Client) -> None:
    response = api_client.get('/_design-system', {'theme': 'not-a-real-theme'})

    assert f'data-theme="{DEFAULT_THEME}"'.encode() in response.content


def test_should_apply_the_theme_from_a_previously_set_cookie(api_client: Client) -> None:
    api_client.cookies[THEME_COOKIE_NAME] = 'idia'

    response = api_client.get('/_design-system')

    assert b'data-theme="idia"' in response.content


def test_should_prefer_the_query_param_theme_over_an_existing_cookie(api_client: Client) -> None:
    api_client.cookies[THEME_COOKIE_NAME] = 'idia'

    response = api_client.get('/_design-system', {'theme': 'amber'})

    assert b'data-theme="amber"' in response.content


def test_should_resolve_every_static_asset_the_shell_references_to_a_real_file() -> None:
    """Every `{% static %}` / `url()` target must exist on the staticfiles path.

    The assertions above only prove the *URL strings* appear in the markup.
    Under the test suite's plain (non-manifest) storage `{% static %}` just
    concatenates, so a typo'd filename, or a font whose `@font-face` src
    points at a path that isn't there, renders exactly the same and 404s
    only in a browser. `finders.find` is what actually resolves the name.
    """
    from django.contrib.staticfiles import finders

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
    from pathlib import Path

    from django.contrib.staticfiles import finders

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
    from pathlib import Path

    from django.contrib.staticfiles import finders

    fonts_css = finders.find('css/fonts.css')
    assert fonts_css is not None
    declarations = Path(fonts_css).read_text()

    shipped = sorted(path.name for path in Path(fonts_css).parent.parent.glob('fonts/*.woff2'))
    assert shipped, 'no woff2 files found alongside fonts.css'

    unreferenced = [name for name in shipped if f'../fonts/{name}' not in declarations]

    assert unreferenced == []
