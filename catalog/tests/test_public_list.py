"""Tests for the public (anonymous) software list — Screen 3 of the handoff.

See `ilifu_catalog.software.views_public`'s module docstring for the
security property this screen exists to guarantee: an anonymous visitor
must not be able to discover which versions are installed, through this
page's content or through anything it links to.
`test_should_expose_no_version_strings_anywhere_in_the_response_body_when_requested_anonymously`
below is the direct test of that property; every other test exercises the
grouping, caching and routing behaviour around it.

Every test needs a real Postgres — `Domain`'s seeded rows come from the 0003
data migration, and `Package`/`Version` writes go through the same trigger-
backed `search_vector` machinery as `test_search.py` (see that module's
docstring); there is no SQLite-compatible path here either.
"""

from __future__ import annotations

import sys
import types
from collections.abc import Iterator

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.core.cache import cache
from django.http import HttpRequest, HttpResponse
from django.test import Client, RequestFactory, override_settings
from django.urls import reverse
from django.utils import timezone

from ilifu_catalog.celery import app
from ilifu_catalog.software.models import (
    UNCATEGORISED_DOMAIN_SLUG,
    Domain,
    Package,
    ScanRoot,
    SoftwareKind,
    Version,
)
from ilifu_catalog.software.tasks_public import regenerate_public_list_cache
from ilifu_catalog.software.views_public import (
    public_list,
    public_list_cache_key,
    render_public_list_html,
    software_route,
)
from ilifu_catalog.theming import DEFAULT_THEME, VALID_THEMES

pytestmark = pytest.mark.django_db

#: A distinctive version string that must never appear in an anonymous
#: response body — chosen to be implausible as an accidental substring of
#: anything else this page renders (a package name, a domain name, static
#: copy), unlike e.g. "1.0" which could coincidentally appear anywhere.
_LEAK_CANARY_VERSION = '9.9.9-leak-canary'


@pytest.fixture(autouse=True)
def _clear_cache() -> Iterator[None]:
    """Every test starts and ends with a cold cache, in either direction.

    Without this, a cache entry a cache-behaviour test deliberately warms
    (or the render-on-miss path warms as a side effect) would leak into an
    unrelated test run later in the same process, or into the next test run
    against the same Redis instance.
    """
    cache.clear()
    yield
    cache.clear()


def _domain(slug: str) -> Domain:
    """One of the six domains seeded by the 0003 data migration, by slug.

    Tests reuse the real seeded domains (`radio-astronomy`,
    `bioinformatics`, ... `uncategorised`) rather than creating their own —
    `Domain.name` is globally unique, and every non-`Uncategorised` domain
    name in `DEFAULT_DOMAINS` is also the exact domain heading text the
    public list renders, so a test asserting on that heading is asserting on
    the same string production would show.
    """
    return Domain.objects.get(slug=slug)


def _package(domain: Domain, *, name: str, slug: str) -> Package:
    return Package.objects.create(
        slug=slug, name=name, domain=domain, source=SoftwareKind.MODULE, blurb=''
    )


def _versioned_package(
    domain: Domain, *, name: str, slug: str, version: str = _LEAK_CANARY_VERSION
) -> Package:
    """A package with a `Version` attached, so its version string exists to leak."""
    package = _package(domain, name=name, slug=slug)
    scan_root = ScanRoot.objects.get_or_create(path='/software/modules', kind=SoftwareKind.MODULE)[
        0
    ]
    Version.objects.create(
        package=package,
        scan_root=scan_root,
        version=version,
        prefix=f'/software/{slug}/{version}',
        modulefile=f'/software/lua/{slug}/{version}.lua',
        record_type=SoftwareKind.MODULE,
        binaries_discovered_via='module_path_walk',
        manpages_discovered_via='module_manpath_walk',
        last_scanned=timezone.now(),
    )
    return package


# --------------------------------------------------------------------------
# the security property: no version data, anywhere
# --------------------------------------------------------------------------


def test_should_expose_no_version_strings_anywhere_in_the_response_body_when_requested_anonymously(
    api_client: Client,
) -> None:
    domain = _domain('radio-astronomy')
    _versioned_package(domain, name='casa', slug='casa', version=_LEAK_CANARY_VERSION)

    response = api_client.get(reverse('software_list'))
    body = response.content.decode()

    assert _LEAK_CANARY_VERSION not in body
    assert 'casa' in body


def test_should_render_package_names_as_plain_text_not_links_when_requested_anonymously(
    api_client: Client,
) -> None:
    domain = _domain('bioinformatics')
    _versioned_package(domain, name='bwa-meth', slug='bwa-meth')

    response = api_client.get(reverse('software_list'))
    body = response.content.decode()

    assert '<span class="public-list__chip">bwa-meth</span>' in body
    assert '<a' not in body.split('public-list__chips')[1].split('</div>')[0]


def test_should_exclude_uncategorised_packages_when_requested_anonymously(
    api_client: Client,
) -> None:
    uncategorised = Domain.objects.get(slug=UNCATEGORISED_DOMAIN_SLUG)
    _versioned_package(uncategorised, name='mystery-tool', slug='mystery-tool')

    response = api_client.get(reverse('software_list'))
    body = response.content.decode()

    assert 'mystery-tool' not in body
    assert 'Uncategorised' not in body


# --------------------------------------------------------------------------
# rendering
# --------------------------------------------------------------------------


def test_should_return_http_200_when_requested_anonymously(api_client: Client) -> None:
    response = api_client.get(reverse('software_list'))

    assert response.status_code == 200


def test_should_render_base_html_when_requested_anonymously(api_client: Client) -> None:
    response = api_client.get(reverse('software_list'))

    template_names = {template.name for template in response.templates if template.name}
    assert 'base.html' in template_names
    assert 'software/public_list.html' in template_names


def test_should_group_packages_under_their_domain_heading_when_requested_anonymously(
    api_client: Client,
) -> None:
    domain = _domain('ml-data-science')
    _versioned_package(domain, name='scikit-learn', slug='scikit-learn')
    _versioned_package(domain, name='dask', slug='dask')

    response = api_client.get(reverse('software_list'))
    body = response.content.decode()

    assert 'ML &amp; data science' in body
    assert '2 packages' in body
    assert 'scikit-learn' in body
    assert 'dask' in body


def test_should_include_an_inline_sign_in_link_when_requested_anonymously(
    api_client: Client,
) -> None:
    response = api_client.get(reverse('software_list'))
    body = response.content.decode()

    login_url = reverse('oidc_authentication_init')
    assert f'href="{login_url}">Sign in</a>' in body


def test_should_show_the_sign_in_with_ilifu_button_in_the_header_when_requested_anonymously(
    api_client: Client,
) -> None:
    response = api_client.get(reverse('software_list'))
    body = response.content.decode()

    assert 'Sign in with ilifu' in body
    assert 'btn--solid' in body


def test_should_show_the_exact_footer_note_when_requested_anonymously(api_client: Client) -> None:
    response = api_client.get(reverse('software_list'))
    body = response.content.decode()

    assert 'Package names only' in body
    assert 'versions and documentation require an account' in body
    assert 'regenerated nightly' in body


def test_should_not_offer_an_account_request_link_when_requested_anonymously(
    api_client: Client,
) -> None:
    """There is no self-service account-request flow, so the link is gone
    rather than pointing at a `#account` anchor that goes nowhere."""
    body = api_client.get(reverse('software_list')).content.decode()

    assert 'request an account' not in body
    assert '#account' not in body


def test_should_link_the_docs_site_when_requested_anonymously(api_client: Client) -> None:
    body = api_client.get(reverse('software_list')).content.decode()

    assert 'https://docs.ilifu.ac.za' in body
    assert '#docs' not in body


@override_settings(DOCS_URL='https://docs.example.org/software')
def test_should_follow_the_configured_docs_url_when_one_is_set(api_client: Client) -> None:
    body = api_client.get(reverse('software_list')).content.decode()

    assert 'https://docs.example.org/software' in body


# --------------------------------------------------------------------------
# caching
# --------------------------------------------------------------------------


def test_should_render_without_error_when_the_cache_is_cold(api_client: Client) -> None:
    assert cache.get(public_list_cache_key(DEFAULT_THEME)) is None

    response = api_client.get(reverse('software_list'))

    assert response.status_code == 200


def test_should_populate_the_cache_after_a_render_on_miss(api_client: Client) -> None:
    api_client.get(reverse('software_list'))

    assert cache.get(public_list_cache_key(DEFAULT_THEME)) is not None


def test_should_serve_the_cached_body_when_the_cache_is_already_warm(api_client: Client) -> None:
    cache.set(public_list_cache_key(DEFAULT_THEME), '<p>cached-sentinel</p>', 3600)

    response = api_client.get(reverse('software_list'))

    assert response.content == b'<p>cached-sentinel</p>'


def test_should_use_a_separate_cache_entry_per_theme_when_a_theme_cookie_is_set(
    api_client: Client,
) -> None:
    api_client.cookies['ilifu_theme'] = 'amber'

    api_client.get(reverse('software_list'))

    assert cache.get(public_list_cache_key('amber')) is not None
    assert cache.get(public_list_cache_key(DEFAULT_THEME)) is None


def test_should_ignore_an_unrecognised_theme_cookie_and_use_the_default_theme_cache_entry(
    api_client: Client,
) -> None:
    api_client.cookies['ilifu_theme'] = 'not-a-real-theme'

    api_client.get(reverse('software_list'))

    assert cache.get(public_list_cache_key(DEFAULT_THEME)) is not None


# --------------------------------------------------------------------------
# render_public_list_html — the shared rendering path
# --------------------------------------------------------------------------


def test_should_render_every_valid_theme_without_raising() -> None:
    for theme in VALID_THEMES:
        html = render_public_list_html(theme=theme)
        assert f'data-theme="{theme}"' in html


def test_should_fall_back_to_the_default_theme_when_given_an_unrecognised_theme() -> None:
    html = render_public_list_html(theme='not-a-real-theme')

    assert f'data-theme="{DEFAULT_THEME}"' in html


# --------------------------------------------------------------------------
# software_route — the shared `/software` dispatcher
# --------------------------------------------------------------------------


def test_should_serve_the_public_list_when_software_is_requested_anonymously(
    api_client: Client,
) -> None:
    domain = _domain('workflow-utilities')
    _versioned_package(domain, name='globus', slug='globus')

    response = api_client.get(reverse('software_list'))

    assert response.status_code == 200
    assert b'globus' in response.content


def test_should_not_serve_the_anonymous_public_list_when_authenticated(
    api_client: Client,
) -> None:
    """`/software` must not show the version-free anonymous list to a signed-in visitor.

    The M3 catalog screen (`views_catalog.catalog_list`) is the real
    authenticated branch `software_route` delegates to — this only asserts
    the one thing that is this module's concern: an authenticated request
    does not fall through to the anonymous-safe rendering path, which would
    silently hide versions from a user who is entitled to see them. Building
    on the catalog screen's own rendered content is `test_catalog_screen.py`'s
    job, not this module's.
    """
    user = get_user_model().objects.create_user(username='a-signed-in-user')
    api_client.force_login(user)

    response = api_client.get(reverse('software_list'))

    template_names = {template.name for template in response.templates if template.name}
    assert 'software/public_list.html' not in template_names


def test_should_dispatch_to_public_list_for_an_anonymous_request() -> None:
    request = RequestFactory().get('/')
    request.user = AnonymousUser()

    response = software_route(request)

    assert response.status_code == 200


def test_should_delegate_to_the_catalog_view_when_authenticated_and_it_exists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`software_route` must use `views_catalog.catalog_list` when it is importable.

    A fake `ilifu_catalog.software.views_catalog` module is injected into
    `sys.modules` (overriding the real M3 module, which exists in this
    codebase already) so this test pins down `software_route`'s delegation
    *contract* — resolve `catalog_list` by name, call it, return exactly
    what it returns — independently of that module's own, separately-tested
    behaviour.
    """
    sentinel_response = HttpResponse(b'catalog-screen-sentinel')

    def _fake_catalog_list(request: HttpRequest) -> HttpResponse:
        return sentinel_response

    fake_module = types.ModuleType('ilifu_catalog.software.views_catalog')
    fake_module.catalog_list = _fake_catalog_list  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, 'ilifu_catalog.software.views_catalog', fake_module)

    user = get_user_model().objects.create_user(username='a-signed-in-user-2')
    request = RequestFactory().get('/')
    request.user = user

    response = software_route(request)

    assert response is sentinel_response


def test_should_fall_back_to_public_list_when_the_catalog_module_has_no_callable_catalog_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_module = types.ModuleType('ilifu_catalog.software.views_catalog')
    fake_module.catalog_list = 'not-a-callable'  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, 'ilifu_catalog.software.views_catalog', fake_module)

    user = get_user_model().objects.create_user(username='a-signed-in-user-3')
    request = RequestFactory().get('/')
    request.user = user

    response = software_route(request)

    assert response.status_code == 200


def test_should_fall_back_to_public_list_when_the_catalog_module_cannot_be_imported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Covers the pre-M3 state directly: `views_catalog` failing to import at all.

    The real module exists in this codebase now, so `import_module` is
    patched to raise `ImportError` for this one name rather than relying on
    the module's absence — this is what actually happened for the whole
    time between the M2 public list landing and M3 landing after it, and
    `software_route` must not 500 for the whole of that window.
    """
    import ilifu_catalog.software.views_public as views_public_module

    real_import_module = views_public_module.import_module

    def _raise_for_views_catalog(name: str) -> object:
        if name == 'ilifu_catalog.software.views_catalog':
            raise ImportError('simulated: views_catalog not built yet')
        return real_import_module(name)

    monkeypatch.setattr(views_public_module, 'import_module', _raise_for_views_catalog)

    user = get_user_model().objects.create_user(username='a-signed-in-user-4')
    request = RequestFactory().get('/')
    request.user = user

    response = software_route(request)

    assert response.status_code == 200
    assert b'Software on the ilifu cluster' in response.content

    assert response.status_code == 200


# --------------------------------------------------------------------------
# the plain `public_list` callable, exposed for the catalog screen to reuse
# --------------------------------------------------------------------------


def test_should_return_a_response_when_public_list_is_called_directly_as_a_plain_callable() -> None:
    request = RequestFactory().get('/')

    response = public_list(request)

    assert response.status_code == 200


# --------------------------------------------------------------------------
# the nightly Celery task
# --------------------------------------------------------------------------


def test_should_populate_every_themes_cache_entry_when_the_nightly_task_runs() -> None:
    for theme in VALID_THEMES:
        assert cache.get(public_list_cache_key(theme)) is None

    regenerate_public_list_cache()

    for theme in VALID_THEMES:
        assert cache.get(public_list_cache_key(theme)) is not None


def test_should_return_every_theme_regenerated_when_the_nightly_task_runs() -> None:
    result = regenerate_public_list_cache()

    assert set(result) == set(VALID_THEMES)


def test_should_reflect_newly_added_packages_after_the_nightly_task_reruns() -> None:
    domain = _domain('languages-compilers')
    regenerate_public_list_cache()
    assert 'newly-added-tool' not in (cache.get(public_list_cache_key(DEFAULT_THEME)) or '')

    _versioned_package(domain, name='newly-added-tool', slug='newly-added-tool')
    regenerate_public_list_cache()

    assert 'newly-added-tool' in cache.get(public_list_cache_key(DEFAULT_THEME))


def test_should_register_every_beat_scheduled_task_name_in_the_worker_registry() -> None:
    """A beat entry naming a task no worker has registered fails silently forever.

    Beat only publishes the *name*; the worker rejects what it cannot resolve.
    Calling `regenerate_public_list_cache()` directly (as the tests above do)
    proves the function works but not that a worker would ever run it — that
    depends on `celery.py`'s second `autodiscover_tasks(related_name=
    'tasks_public')`, since Celery's default only ever imports `tasks.py`.
    `import_default_modules()` is what a real worker does at startup, so this
    exercises the same path.
    """
    app.loader.import_default_modules()

    scheduled = [entry['task'] for entry in app.conf.beat_schedule.values()]

    assert scheduled, 'no beat schedule configured'
    for task_name in scheduled:
        assert task_name in app.tasks, task_name
