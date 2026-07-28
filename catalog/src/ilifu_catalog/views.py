"""Liveness and readiness views for the ilifu Software Catalog."""

from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import render

from ilifu_catalog.theming import THEME_COOKIE_NAME, VALID_THEMES, resolve_theme


def healthz(request: HttpRequest) -> JsonResponse:
    """Report that the process is alive.

    This is a liveness probe, not a readiness probe: it must not touch the
    database, cache, or any other external dependency, so that an unhealthy
    downstream service never causes an orchestrator to kill a process that is
    otherwise able to serve traffic.
    """
    return JsonResponse({'status': 'ok'})


# NOTE: `design_system_scaffold` and its route, template and test module are
# scaffolding for the UI-foundation milestone only — the real screens
# (catalog, request, public, admin) don't exist yet, so nothing else
# exercises base.html. Delete this view, `scaffold_design_system_demo.html`,
# the `/_design-system` path in urls.py, and test_base_template.py once the
# first real screen renders base.html instead.
def design_system_scaffold(request: HttpRequest) -> HttpResponse:
    """Render base.html with representative content, for visual and automated checking.

    There is no user preference field yet (that model belongs to the auth
    agent's work), so theme resolution here only ever has a cookie to fall
    back on — but it goes through the same `resolve_theme` every real screen
    will use, so this exercises that composition too. `?theme=` lets a
    developer switch themes by hand while looking at the page; it is not the
    product's theme switcher (there isn't one yet — theme is meant to be a
    stored user preference, not a page control).
    """
    requested_theme = request.GET.get('theme')
    cookie_theme = (
        requested_theme
        if requested_theme in VALID_THEMES
        else request.COOKIES.get(THEME_COOKIE_NAME)
    )
    theme = resolve_theme(None, cookie_theme)

    response = render(
        request,
        'scaffold_design_system_demo.html',
        {
            'theme': theme,
            'header_stats': '1,412 packages · 8,930 binaries · scanned 12 min ago',
            'header_nav_links': [
                {'label': 'request software', 'url': '#request'},
                {'label': 'docs', 'url': '#docs'},
                {'label': 'support', 'url': '#support'},
            ],
            'header_user': {'initials': 'nm', 'username': 'n.mokoena'},
        },
    )
    if requested_theme in VALID_THEMES:
        response.set_cookie(THEME_COOKIE_NAME, requested_theme)
    return response
