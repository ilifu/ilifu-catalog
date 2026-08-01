"""Tests for the admin scan-configuration screen — screen 4 of the handoff.

Two properties are load-bearing here and get tests of their own rather than
being asserted in passing:

- **The gate.** The screen exists to let staff supply the one thing only
  staff can (where to scan), so every route — the screen *and* every
  mutating endpoint behind it — must refuse a signed-in non-admin outright,
  not merely leave it un-linked. `test_should_refuse_*` covers each route by
  name via `ADMIN_ROUTES`, so a route added without a gate fails here. The
  same table also drives
  `test_should_refuse_a_get_on_every_post_only_admin_route`: `CsrfViewMiddleware`
  exempts safe methods, so a state-changing route that answers GET is
  reachable cross-site with no token at all.
- **Nothing on the screen is fabricated.** The watcher log, the index
  numbers and the request queue all come from real rows, and the two numbers
  this system cannot honestly measure (a full-rescan estimate, a count of
  failed scan jobs) are marked as unmeasured rather than filled with the
  design's sample values. `test_should_not_*` pins that down.

Everything needs a real Postgres: the index card measures the catalogue's
on-disk size with `pg_total_relation_size`, and the screen's counts run
against real rows.
"""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import Iterator
from typing import cast

import pytest
from django.contrib.auth.models import Group, User
from django.core.cache import cache
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from ilifu_catalog.accounts.permissions import ADMIN_GROUP_NAME
from ilifu_catalog.requests_app.models import RequestStatus, SoftwareRequest
from ilifu_catalog.software import views_admin, views_catalog
from ilifu_catalog.software.models import (
    DEFAULT_DOMAINS,
    UNCATEGORISED_DOMAIN_SLUG,
    BinaryDiscoveryMethod,
    CategoryRule,
    CategoryRuleType,
    ChangeEvent,
    ChangeEventKind,
    Domain,
    ManPageDiscoveryMethod,
    Package,
    ScanRoot,
    ScanRootStatus,
    SoftwareKind,
    Version,
)

pytestmark = pytest.mark.django_db

SCAN_URL = '/admin/scan'
ROOT_CREATE_URL = '/admin/scan/roots'
RESCAN_URL = '/admin/scan/rescan'
RULES_URL = '/admin/rules'
RECATEGORISE_URL = '/admin/recategorise'
#: The catalog screen's detail-pane control. Admin-gated, so it is covered by
#: the gate tests here rather than by a second table of its own.
CATEGORISE_URL = '/categorise'
DOMAIN_CREATE_URL = '/admin/domains'

#: Every admin-gated route in the project, as (method, url-builder,
#: refuses_get). Used by the three gate tests so a new admin route cannot be
#: added without being covered by all of them.
#:
#: Most of these are this screen's, but the properties asserted below are
#: properties of `admin_required`, not of a screen — so `/categorise`, which
#: belongs to the *catalog* screen's detail pane, is listed here too. A second
#: table in `test_catalog_screen.py` would reintroduce exactly the
#: forgot-to-cover-the-new-route gap this one exists to close.
#:
#: `refuses_get` marks a POST-only route — one that changes stored state and
#: has no read to serve, so it must answer 405 to GET (see
#: `test_should_refuse_a_get_on_every_post_only_admin_route` for why that is
#: a security property, not tidiness). `RULES_URL` is the one route that
#: appears twice: its GET lists the mapping rules and its POST adds one, so
#: it is the single entry here that mutates and still answers GET.
ADMIN_ROUTES: tuple[tuple[str, str, bool], ...] = (
    ('get', SCAN_URL, False),
    ('post', ROOT_CREATE_URL, True),
    ('post', '/admin/scan/roots/{root_id}', True),
    ('post', RESCAN_URL, True),
    ('post', '/admin/requests/{request_id}', True),
    ('get', RULES_URL, False),
    ('post', RULES_URL, False),
    ('post', '/admin/rules/{rule_id}/delete', True),
    ('post', RECATEGORISE_URL, True),
    ('post', CATEGORISE_URL, True),
    ('post', DOMAIN_CREATE_URL, True),
    ('post', '/admin/domains/{domain_id}', True),
    ('post', '/admin/domains/{domain_id}/delete', True),
)

#: The subset of `ADMIN_ROUTES` that must answer 405 to GET.
POST_ONLY_ADMIN_ROUTES: tuple[str, ...] = tuple(
    url_template for _, url_template, refuses_get in ADMIN_ROUTES if refuses_get
)

HTMX_HEADERS = {'HTTP_HX_REQUEST': 'true'}

#: Every query one steady-state full render of the screen may issue: the
#: signed-in user, their group check and their stored theme preference, the
#: roots, the change-event log, the index size, the request queue and its
#: "N new" count, and the uncategorised-package count. Neither the header's
#: stats line nor the INDEX card's four counts appear in the list — both
#: read the shared 60 s cache (see `views_catalog.index_counts`), so the
#: tests that assert on this number render once first to warm that entry,
#: and count the *second* render: the steady state every request but one a
#: minute actually pays. Deliberately a literal here rather than a constant
#: the view exports — see
#: `test_should_render_the_screen_within_a_fixed_query_budget`.
SCREEN_QUERY_BUDGET = 9


# --------------------------------------------------------------------------
# fixtures and builders
# --------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _clear_cache() -> Iterator[None]:
    """Every test starts and ends with a cold cache, in either direction.

    The header stats are cached (see `views_catalog._index_stats`) and the
    suite runs against a real Redis that outlives any one test — without
    this, whether the query-count tests below meet their budget would
    depend on which test ran before them.
    """
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def admin_user() -> User:
    user = User.objects.create_user(username='s.staff', password='irrelevant')
    user.groups.add(Group.objects.create(name=ADMIN_GROUP_NAME))
    return user


@pytest.fixture
def plain_user() -> User:
    return User.objects.create_user(username='n.mokoena', password='irrelevant')


@pytest.fixture
def client(admin_user: User) -> Client:
    """A client signed in as a member of `ilifu-software-admin`."""
    signed_in = Client()
    signed_in.force_login(admin_user)
    return signed_in


@pytest.fixture
def plain_client(plain_user: User) -> Client:
    """A client signed in as an ordinary catalogue user — never an admin."""
    signed_in = Client()
    signed_in.force_login(plain_user)
    return signed_in


@pytest.fixture
def domains() -> dict[str, Domain]:
    """The seeded domains, keyed by slug (the seed migration creates them)."""
    return {domain.slug: domain for domain in Domain.objects.all()}


def _root(
    path: str,
    *,
    kind: str = SoftwareKind.MODULE,
    status: str = ScanRootStatus.HEALTHY,
    item_count: int = 0,
    enabled: bool = True,
    last_scanned: dt.datetime | None = None,
) -> ScanRoot:
    return ScanRoot.objects.create(
        path=path,
        kind=kind,
        status=status,
        item_count=item_count,
        enabled=enabled,
        last_scanned=last_scanned,
    )


def _package(name: str, *, domain_slug: str = 'radio-astronomy') -> Package:
    return Package.objects.create(
        slug=name.lower().replace(' ', '-'),
        name=name,
        domain=Domain.objects.get(slug=domain_slug),
        source=SoftwareKind.MODULE,
        blurb=f'{name} blurb',
    )


def _version(package: Package, scan_root: ScanRoot, version: str = '1.0') -> Version:
    return Version.objects.create(
        package=package,
        scan_root=scan_root,
        version=version,
        prefix=f'/opt/{package.name}/{version}',
        modulefile=f'/modules/{package.name}/{version}.lua',
        record_type=SoftwareKind.MODULE,
        binaries_discovered_via=BinaryDiscoveryMethod.MODULE_PATH_WALK,
        manpages_discovered_via=ManPageDiscoveryMethod.MODULE_MANPATH_WALK,
        last_scanned=timezone.now(),
    )


def _event(
    scan_root: ScanRoot,
    *,
    kind: str = ChangeEventKind.ADDED,
    description: str = 'casa/6.6.4',
    at: dt.datetime | None = None,
) -> ChangeEvent:
    event = ChangeEvent.objects.create(
        scan_root=scan_root, kind=kind, target_description=description
    )
    if at is not None:
        # `timestamp` is `auto_now_add`, so it can only be moved afterwards.
        ChangeEvent.objects.filter(pk=event.pk).update(timestamp=at)
        event.refresh_from_db()
    return event


def _software_request(
    user: User,
    *,
    name: str = 'bwa-meth',
    version: str = '0.2.7',
    status: str = RequestStatus.NEW,
) -> SoftwareRequest:
    return SoftwareRequest.objects.create(
        user=user,
        name=name,
        version=version,
        source_url='https://github.com/example/example',
        status=status,
    )


def _bioinformatics() -> Domain:
    return Domain.objects.get(slug='bioinformatics')


def _rule(pattern: str, *, domain_slug: str = 'bioinformatics', priority: int = 10) -> CategoryRule:
    return CategoryRule.objects.create(
        pattern=pattern,
        rule_type=CategoryRuleType.KEYWORD,
        domain=Domain.objects.get(slug=domain_slug),
        priority=priority,
    )


def _query_count(call: object) -> int:
    """How many queries `call` (a zero-argument callable) issues."""
    with CaptureQueriesContext(connection) as captured:
        call()  # type: ignore[operator]
    return len(captured)


@pytest.fixture
def seeded(admin_user: User) -> ScanRoot:
    """One of everything the screen renders, so a bare GET has real data."""
    scanned_at = timezone.now() - dt.timedelta(minutes=12)
    module_root = _root('/idia/software/modules', item_count=412, last_scanned=scanned_at)
    container_root = _root(
        '/idia/software/containers',
        kind=SoftwareKind.CONTAINER,
        item_count=96,
        last_scanned=scanned_at,
    )
    package = _package('casa')
    _version(package, module_root, '6.6.4')
    _event(module_root)
    _event(container_root, kind=ChangeEventKind.REMOVED, description='gatk/4.5.0')
    _software_request(admin_user)
    _rule('casa', domain_slug='radio-astronomy')
    return module_root


# --------------------------------------------------------------------------
# the gate — the whole security premise of the screen
# --------------------------------------------------------------------------


@pytest.mark.parametrize(('method', 'url_template', 'refuses_get'), ADMIN_ROUTES)
def test_should_redirect_to_login_when_an_anonymous_visitor_hits_an_admin_route(
    api_client: Client, admin_user: User, method: str, url_template: str, refuses_get: bool
) -> None:
    url = url_template.format(
        root_id=_root('/a').pk, request_id=1, rule_id=1, domain_id=_bioinformatics().pk
    )

    response = getattr(api_client, method)(url)

    assert response.status_code == 302
    assert reverse('oidc_authentication_init') in response['Location']


@pytest.mark.parametrize(('method', 'url_template', 'refuses_get'), ADMIN_ROUTES)
def test_should_refuse_a_signed_in_non_admin_when_they_hit_an_admin_route(
    plain_client: Client, plain_user: User, method: str, url_template: str, refuses_get: bool
) -> None:
    """A logged-in ordinary user is refused outright, not merely un-linked."""
    root = _root('/a')
    software_request = _software_request(plain_user)
    rule = _rule('bwa')
    url = url_template.format(
        root_id=root.pk,
        request_id=software_request.pk,
        rule_id=rule.pk,
        domain_id=_bioinformatics().pk,
    )

    response = getattr(plain_client, method)(url)

    assert response.status_code == 403


@pytest.mark.parametrize('url_template', POST_ONLY_ADMIN_ROUTES)
def test_should_refuse_a_get_on_every_post_only_admin_route(
    client: Client, admin_user: User, seeded: ScanRoot, url_template: str
) -> None:
    """A mutating route must answer 405 to GET, and change nothing.

    `CsrfViewMiddleware` exempts safe methods, so a mutating view that also
    answers GET is reachable cross-site with no token: an `<img src>` in a
    page an admin merely opens would delete a mapping rule, re-queue every
    scan root, or start a recategorise. Asserted per route from the same
    table the gate tests walk, so a new mutating route cannot be added
    without `require_POST`.
    """
    software_request = SoftwareRequest.objects.get()
    rule = CategoryRule.objects.get(pattern='casa')
    url = url_template.format(
        root_id=seeded.pk,
        request_id=software_request.pk,
        rule_id=rule.pk,
        domain_id=_bioinformatics().pk,
    )
    before = (
        sorted(ScanRoot.objects.values_list('pk', 'path', 'status', 'enabled')),
        sorted(CategoryRule.objects.values_list('pk', 'pattern', 'domain_id')),
        sorted(SoftwareRequest.objects.values_list('pk', 'status', 'admin_note')),
        sorted(Package.objects.values_list('pk', 'domain_id')),
    )

    response = client.get(url)

    assert response.status_code == 405
    assert before == (
        sorted(ScanRoot.objects.values_list('pk', 'path', 'status', 'enabled')),
        sorted(CategoryRule.objects.values_list('pk', 'pattern', 'domain_id')),
        sorted(SoftwareRequest.objects.values_list('pk', 'status', 'admin_note')),
        sorted(Package.objects.values_list('pk', 'domain_id')),
    )


def test_should_never_mutate_anything_when_a_non_admin_posts_to_a_root_route(
    plain_client: Client,
) -> None:
    plain_client.post(ROOT_CREATE_URL, {'path': '/evil/modules', 'kind': SoftwareKind.MODULE})

    assert not ScanRoot.objects.filter(path='/evil/modules').exists()


def test_should_render_the_screen_when_the_user_carries_the_admin_group(
    client: Client, seeded: ScanRoot
) -> None:
    response = client.get(SCAN_URL)

    assert response.status_code == 200
    body = response.content.decode()
    assert 'Scan configuration' in body
    assert 'admin only' in body
    # A deliberate departure from the handoff spec, which pins the copy
    # "keycloak group: <name>" in this slot. Admin no longer comes from a
    # Keycloak group — the realm sends no group claim — so that sentence would
    # be a lie told on the one screen whose readers act on it. See the README's
    # list of documented deviations.
    assert 'admin allow-list: ILIFU_ADMIN_EMAILS' in body
    assert 'keycloak group' not in body


# --------------------------------------------------------------------------
# module and container roots
# --------------------------------------------------------------------------


def test_should_list_module_and_container_roots_in_separate_tables(
    client: Client, seeded: ScanRoot
) -> None:
    body = client.get(SCAN_URL).content.decode()

    assert 'MODULE ROOTS' in body.upper()
    assert 'CONTAINER ROOTS' in body.upper()
    assert '/idia/software/modules' in body
    assert '412 modulefiles' in body
    assert '96 .sif' in body


def test_should_explain_that_registering_a_root_authorises_rather_than_scans(
    client: Client, seeded: ScanRoot
) -> None:
    """The corrected copy is the deliverable, so it gets a test of its own.

    The old explanations described the scan itself beside a `/path/to/...`
    text box, which read as "type a path here and it will be scanned" — and
    made unticking `enabled` look like a way to stop a scan. The rewritten
    copy must say what a row actually does: authorise a collector upload
    whose `--root` matches, and start nothing.
    """
    body = client.get(SCAN_URL).content.decode()

    assert 'starts no scan' in body
    assert 'must match its path exactly' in body
    assert body.count('--root &lt;path&gt;') >= 2  # one per table, module and container


def test_should_dash_the_count_when_a_root_has_never_been_scanned(client: Client) -> None:
    """`item_count` is 0 until a snapshot lands; "0 modulefiles" would lie."""
    _root('/users/shared/modules', status=ScanRootStatus.UNREADABLE, last_scanned=None)

    body = client.get(SCAN_URL).content.decode()

    assert 'unreadable' in body
    assert '—' in body
    assert '0 modulefiles' not in body


def test_should_create_a_scan_root_when_an_admin_adds_a_path(client: Client) -> None:
    response = client.post(
        ROOT_CREATE_URL,
        {'path': '/cbio/soft/modules', 'kind': SoftwareKind.MODULE},
        **HTMX_HEADERS,
    )

    assert response.status_code == 200
    created = ScanRoot.objects.get(path='/cbio/soft/modules')
    assert created.kind == SoftwareKind.MODULE
    assert created.enabled is True
    # A freshly added root has never been scanned: queued is the truthful
    # starting status, and it is what the collector's next snapshot clears.
    assert created.status == ScanRootStatus.QUEUED


def test_should_create_a_container_root_when_the_container_form_is_used(client: Client) -> None:
    client.post(
        ROOT_CREATE_URL,
        {'path': '/cbio/images', 'kind': SoftwareKind.CONTAINER},
        **HTMX_HEADERS,
    )

    assert ScanRoot.objects.get(path='/cbio/images').kind == SoftwareKind.CONTAINER


def test_should_store_the_path_as_the_collector_sends_it_when_it_has_a_trailing_slash(
    client: Client,
) -> None:
    """`/data/modules/` and `--root /data/modules/` must not disagree.

    The collector sends `str(pathlib.Path(root))`, which normalises the
    trailing slash away; ingest matches on string equality, and the 403 it
    answers deliberately refuses to explain itself to a token. Stored
    unnormalised, a root registered with a trailing slash is permanently
    un-uploadable and looks correct on the screen.
    """
    client.post(
        ROOT_CREATE_URL,
        {'path': '/cbio/soft/modules/', 'kind': SoftwareKind.MODULE},
        **HTMX_HEADERS,
    )

    assert ScanRoot.objects.get().path == '/cbio/soft/modules'


def test_should_normalise_the_path_the_way_pathlib_does_when_adding_a_root(
    client: Client,
) -> None:
    """Doubled and trailing separators collapse exactly as `str(Path)` does."""
    client.post(
        ROOT_CREATE_URL,
        {'path': '/cbio//soft/./modules//', 'kind': SoftwareKind.MODULE},
        **HTMX_HEADERS,
    )

    assert ScanRoot.objects.get().path == '/cbio/soft/modules'


def test_should_treat_a_trailing_slash_variant_as_a_duplicate_when_adding_a_root(
    client: Client,
) -> None:
    _root('/idia/software/modules')

    response = client.post(
        ROOT_CREATE_URL,
        {'path': '/idia/software/modules/', 'kind': SoftwareKind.MODULE},
        **HTMX_HEADERS,
    )

    assert ScanRoot.objects.count() == 1
    assert 'already' in response.content.decode()


def test_should_normalise_a_trailing_slash_when_editing_a_roots_path(client: Client) -> None:
    root = _root('/idia/software/modules')

    client.post(
        f'/admin/scan/roots/{root.pk}',
        {'path': '/idia/software/modules2/', 'enabled': 'on'},
        **HTMX_HEADERS,
    )

    root.refresh_from_db()
    assert root.path == '/idia/software/modules2'


def test_should_refuse_a_relative_path_when_adding_a_root(client: Client) -> None:
    response = client.post(
        ROOT_CREATE_URL, {'path': 'relative/modules', 'kind': SoftwareKind.MODULE}, **HTMX_HEADERS
    )

    assert not ScanRoot.objects.filter(path='relative/modules').exists()
    assert 'absolute' in response.content.decode()


def test_should_refuse_an_empty_path_when_adding_a_root(client: Client) -> None:
    client.post(ROOT_CREATE_URL, {'path': '   ', 'kind': SoftwareKind.MODULE}, **HTMX_HEADERS)

    assert ScanRoot.objects.count() == 0


def test_should_refuse_an_unknown_kind_when_adding_a_root(client: Client) -> None:
    client.post(ROOT_CREATE_URL, {'path': '/some/path', 'kind': 'wishful'}, **HTMX_HEADERS)

    assert not ScanRoot.objects.filter(path='/some/path').exists()


def test_should_refuse_a_duplicate_path_when_adding_a_root(client: Client) -> None:
    _root('/idia/software/modules')

    response = client.post(
        ROOT_CREATE_URL,
        {'path': '/idia/software/modules', 'kind': SoftwareKind.MODULE},
        **HTMX_HEADERS,
    )

    assert ScanRoot.objects.filter(path='/idia/software/modules').count() == 1
    assert 'already' in response.content.decode()


def test_should_redirect_back_to_the_screen_when_a_root_is_added_without_htmx(
    client: Client,
) -> None:
    response = client.post(ROOT_CREATE_URL, {'path': '/a/b', 'kind': SoftwareKind.MODULE})

    assert response.status_code == 302
    assert response['Location'] == SCAN_URL
    assert ScanRoot.objects.filter(path='/a/b').exists()


def test_should_edit_a_roots_path_when_an_admin_saves_the_edit_form(client: Client) -> None:
    root = _root('/idia/software/modules')

    client.post(
        f'/admin/scan/roots/{root.pk}',
        {'path': '/idia/software/modules2', 'enabled': 'on'},
        **HTMX_HEADERS,
    )

    root.refresh_from_db()
    assert root.path == '/idia/software/modules2'
    assert root.enabled is True


def test_should_disable_a_root_when_the_enabled_box_is_cleared(client: Client) -> None:
    root = _root('/idia/software/modules')

    client.post(f'/admin/scan/roots/{root.pk}', {'path': root.path}, **HTMX_HEADERS)

    root.refresh_from_db()
    assert root.enabled is False


def test_should_re_enable_a_root_when_the_enabled_box_is_ticked_again(client: Client) -> None:
    root = _root('/idia/software/modules', enabled=False)

    client.post(
        f'/admin/scan/roots/{root.pk}',
        {'path': root.path, 'enabled': 'on'},
        **HTMX_HEADERS,
    )

    root.refresh_from_db()
    assert root.enabled is True


def test_should_leave_the_root_alone_when_an_edit_would_collide_with_another_path(
    client: Client,
) -> None:
    first = _root('/idia/software/modules')
    _root('/cbio/soft/modules')

    response = client.post(
        f'/admin/scan/roots/{first.pk}',
        {'path': '/cbio/soft/modules', 'enabled': 'on'},
        **HTMX_HEADERS,
    )

    first.refresh_from_db()
    assert first.path == '/idia/software/modules'
    assert 'already' in response.content.decode()


# --------------------------------------------------------------------------
# the watcher card — status, the honest log, and "rescan all"
# --------------------------------------------------------------------------


def test_should_mark_every_enabled_root_queued_when_rescan_all_is_posted(
    client: Client,
) -> None:
    module_root = _root('/idia/software/modules', status=ScanRootStatus.HEALTHY)
    container_root = _root(
        '/idia/software/containers', kind=SoftwareKind.CONTAINER, status=ScanRootStatus.HEALTHY
    )

    response = client.post(RESCAN_URL, **HTMX_HEADERS)

    assert response.status_code == 200
    module_root.refresh_from_db()
    container_root.refresh_from_db()
    assert module_root.status == ScanRootStatus.QUEUED
    assert container_root.status == ScanRootStatus.QUEUED


def test_should_leave_a_disabled_root_alone_when_rescan_all_is_posted(client: Client) -> None:
    disabled = _root('/retired/modules', enabled=False, status=ScanRootStatus.HEALTHY)

    client.post(RESCAN_URL, **HTMX_HEADERS)

    disabled.refresh_from_db()
    assert disabled.status == ScanRootStatus.HEALTHY


def test_should_render_real_change_events_in_the_watcher_log(client: Client) -> None:
    root = _root('/idia/software/modules')
    _event(root, kind=ChangeEventKind.ADDED, description='casa/6.6.4')
    _event(root, kind=ChangeEventKind.REMOVED, description='gatk/4.5.0')

    body = client.get(SCAN_URL).content.decode()

    assert 'casa/6.6.4' in body
    assert 'gatk/4.5.0' in body
    assert '/idia/software/modules' in body


def test_should_say_so_plainly_when_no_scan_activity_has_been_recorded(client: Client) -> None:
    """An empty log, never a plausible-looking invented one."""
    _root('/idia/software/modules')

    body = client.get(SCAN_URL).content.decode()

    assert 'No scan activity recorded yet' in body
    for invented in ('inotify: modulefile changed', 'parsed prepend_path', 'indexed 12 binaries'):
        assert invented not in body


def test_should_report_the_newest_change_event_as_the_last_event(client: Client) -> None:
    root = _root('/idia/software/modules')
    _event(root, description='old', at=timezone.now() - dt.timedelta(days=3))
    _event(root, description='new', at=timezone.now() - dt.timedelta(minutes=4))

    body = client.get(SCAN_URL).content.decode()

    assert 'last event 4' in body


def test_should_say_the_watcher_is_awaiting_a_first_scan_when_no_root_was_ever_scanned(
    client: Client,
) -> None:
    _root('/idia/software/modules', last_scanned=None)

    body = client.get(SCAN_URL).content.decode()

    assert 'awaiting first scan' in body


def test_should_say_no_roots_are_configured_when_there_are_none(client: Client) -> None:
    body = client.get(SCAN_URL).content.decode()

    assert 'no roots configured' in body


def test_should_report_the_watcher_as_receiving_scans_when_a_snapshot_landed_recently(
    client: Client,
) -> None:
    _root('/idia/software/modules', last_scanned=timezone.now() - dt.timedelta(minutes=5))

    body = client.get(SCAN_URL).content.decode()

    assert 'receiving scans' in body


def test_should_report_stalled_when_the_newest_snapshot_is_older_than_the_window(
    client: Client,
) -> None:
    _root(
        '/idia/software/modules',
        last_scanned=timezone.now() - views_admin.WATCHER_FRESH_WINDOW - dt.timedelta(hours=1),
    )

    body = client.get(SCAN_URL).content.decode()

    assert 'no recent scans' in body


def test_should_not_claim_a_count_of_failed_scan_jobs(client: Client, seeded: ScanRoot) -> None:
    """Nothing records a failed scan, so no such count may be printed."""
    body = client.get(SCAN_URL).content.decode()

    assert '0 failed' not in body


def test_should_count_unreadable_roots_rather_than_invented_failures(client: Client) -> None:
    _root('/users/shared/modules', status=ScanRootStatus.UNREADABLE)

    body = client.get(SCAN_URL).content.decode()

    assert '1 root unreadable' in body


# --------------------------------------------------------------------------
# the sidebar — index stats
# --------------------------------------------------------------------------


def test_should_count_real_rows_in_the_index_card(client: Client, seeded: ScanRoot) -> None:
    body = client.get(SCAN_URL).content.decode()

    assert 'packages' in body
    assert 'versions' in body
    assert 'man pages' in body
    # One package, one version were seeded — the design's 1,412 must not appear.
    assert '1,412' not in body


def test_should_serve_the_index_card_counts_from_the_shared_cache_within_the_ttl(
    seeded: ScanRoot,
) -> None:
    # The card's four COUNT(*)s were the header tax's twin: computed live on
    # every admin render, beside a header serving cached copies of the same
    # numbers. Steady state leaves only the index-size probe on the database.
    views_catalog.index_counts()  # warm the shared entry

    assert _query_count(views_admin._index_context) == 1


def test_should_keep_the_card_on_the_headers_counts_when_the_index_changes_within_the_ttl(
    seeded: ScanRoot,
) -> None:
    # Stale is fine; disagreeing is not. The minute after an ingest apply is
    # exactly when an admin reads this screen to confirm the apply worked,
    # and the header and the INDEX card must tell one story until the TTL
    # turns over — so both read the one cache entry, never a mix of cached
    # and live numbers.
    assert '1 package' in views_catalog._index_stats()  # warms the shared entry

    _package('wsclean')
    stats = cast('tuple[views_admin.IndexStat, ...]', views_admin._index_context()['index_stats'])
    packages = next(stat for stat in stats if stat.label == 'packages')

    assert packages.value == '1'


def test_should_not_invent_a_full_rescan_estimate(client: Client, seeded: ScanRoot) -> None:
    """No scan duration is recorded anywhere, so the estimate is marked unmeasured."""
    body = client.get(SCAN_URL).content.decode()

    assert 'full rescan' in body
    assert 'not measured' in body
    assert '~19 min' not in body


def test_should_measure_the_index_size_from_postgres(client: Client, seeded: ScanRoot) -> None:
    body = client.get(SCAN_URL).content.decode()

    assert 'index size' in body
    assert '218 MB' not in body


def test_should_report_the_index_size_as_unmeasured_on_a_non_postgres_backend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(connection, 'vendor', 'sqlite')

    assert views_admin.index_size_bytes() is None


# --------------------------------------------------------------------------
# the sidebar — request queue triage
# --------------------------------------------------------------------------


def test_should_show_the_new_request_count_and_real_rows(
    client: Client, admin_user: User, plain_user: User
) -> None:
    _software_request(plain_user, name='bwa-meth')
    _software_request(admin_user, name='casacore', status=RequestStatus.BUILDING)

    body = client.get(SCAN_URL).content.decode()

    assert '1 new' in body
    assert 'bwa-meth' in body
    assert 'n.mokoena' in body


def test_should_move_a_request_through_the_queue_when_an_admin_triages_it(
    client: Client, plain_user: User
) -> None:
    software_request = _software_request(plain_user)

    response = client.post(
        f'/admin/requests/{software_request.pk}',
        {'status': RequestStatus.BUILDING, 'admin_note': 'building against gcc 13'},
        **HTMX_HEADERS,
    )

    assert response.status_code == 200
    software_request.refresh_from_db()
    assert software_request.status == RequestStatus.BUILDING
    assert software_request.admin_note == 'building against gcc 13'


def test_should_refuse_an_unknown_status_when_triaging_a_request(
    client: Client, plain_user: User
) -> None:
    software_request = _software_request(plain_user)

    client.post(
        f'/admin/requests/{software_request.pk}',
        {'status': 'wishful', 'admin_note': ''},
        **HTMX_HEADERS,
    )

    software_request.refresh_from_db()
    assert software_request.status == RequestStatus.NEW


def test_should_keep_the_existing_note_when_triage_posts_no_note(
    client: Client, plain_user: User
) -> None:
    software_request = _software_request(plain_user)
    software_request.admin_note = 'already said this'
    software_request.save(update_fields=['admin_note'])

    client.post(
        f'/admin/requests/{software_request.pk}',
        {'status': RequestStatus.ACCEPTED},
        **HTMX_HEADERS,
    )

    software_request.refresh_from_db()
    assert software_request.admin_note == 'already said this'
    assert software_request.status == RequestStatus.ACCEPTED


def test_should_flag_a_request_when_support_was_never_notified(
    client: Client, plain_user: User
) -> None:
    """`support_notified_at` still NULL means the notification email never

    went out (relay down past the retry budget, or a dead broker) — the
    admin queue is the one place that failure is designed to surface.

    The marker is a `!` glyph, not the phrase: the queue row lives in a
    300px sidebar where the package name is the only shrinkable element,
    so a worded badge ellipsized the name on exactly the rows needing
    attention. The wording survives as the glyph's title/aria-label.
    """
    _software_request(plain_user)

    body = client.get(SCAN_URL).content.decode()

    assert 'title="support not notified"' in body


def test_should_not_flag_a_request_when_support_was_notified(
    client: Client, plain_user: User
) -> None:
    software_request = _software_request(plain_user)
    SoftwareRequest.objects.filter(pk=software_request.pk).update(
        support_notified_at=timezone.now()
    )

    body = client.get(SCAN_URL).content.decode()

    assert 'support not notified' not in body


# --------------------------------------------------------------------------
# the sidebar — category mapping
# --------------------------------------------------------------------------


def test_should_count_uncategorised_packages_in_the_mapping_card(client: Client) -> None:
    _package('mystery', domain_slug=UNCATEGORISED_DOMAIN_SLUG)
    _package('casa')

    body = client.get(SCAN_URL).content.decode()

    assert '1 package is uncategorised' in body
    assert 'not guesswork' in body


def test_should_list_the_real_category_rules_when_the_mapping_panel_is_opened(
    client: Client,
) -> None:
    _rule('bwa', domain_slug='bioinformatics', priority=20)

    body = client.get(RULES_URL, **HTMX_HEADERS).content.decode()

    assert 'bwa' in body
    assert 'Bioinformatics' in body


def test_should_render_the_rules_panel_inline_when_the_screen_is_loaded_with_rules(
    client: Client,
) -> None:
    _rule('bwa')

    body = client.get(f'{SCAN_URL}?rules=1').content.decode()

    assert 'bwa' in body


def test_should_create_a_category_rule_when_an_admin_adds_one(client: Client) -> None:
    bioinformatics = Domain.objects.get(slug='bioinformatics')

    client.post(
        RULES_URL,
        {
            'pattern': 'flux-calibration-toolkit',
            'rule_type': CategoryRuleType.KEYWORD,
            'domain': str(bioinformatics.pk),
            'priority': '30',
        },
        **HTMX_HEADERS,
    )

    created = CategoryRule.objects.get(pattern='flux-calibration-toolkit')
    assert created.domain_id == bioinformatics.pk
    assert created.priority == 30


def test_should_refuse_an_uncompilable_regex_rule(client: Client) -> None:
    bioinformatics = Domain.objects.get(slug='bioinformatics')

    response = client.post(
        RULES_URL,
        {
            'pattern': '(unclosed',
            'rule_type': CategoryRuleType.REGEX,
            'domain': str(bioinformatics.pk),
            'priority': '30',
        },
        **HTMX_HEADERS,
    )

    assert not CategoryRule.objects.filter(pattern='(unclosed').exists()
    assert 'regular expression' in response.content.decode()


def test_should_refuse_a_rule_with_no_domain(client: Client) -> None:
    response = client.post(
        RULES_URL,
        {'pattern': 'orphan', 'rule_type': CategoryRuleType.KEYWORD, 'domain': ''},
        **HTMX_HEADERS,
    )

    assert not CategoryRule.objects.filter(pattern='orphan').exists()
    assert 'Choose a domain' in response.content.decode()


def test_should_refuse_a_rule_with_no_pattern(client: Client) -> None:
    bioinformatics = Domain.objects.get(slug='bioinformatics')

    response = client.post(
        RULES_URL,
        {
            'pattern': '   ',
            'rule_type': CategoryRuleType.KEYWORD,
            'domain': str(bioinformatics.pk),
        },
        **HTMX_HEADERS,
    )

    assert 'needs a pattern' in response.content.decode()


def test_should_refuse_a_rule_of_an_unknown_type(client: Client) -> None:
    bioinformatics = Domain.objects.get(slug='bioinformatics')

    response = client.post(
        RULES_URL,
        {'pattern': 'wishful', 'rule_type': 'vibes', 'domain': str(bioinformatics.pk)},
        **HTMX_HEADERS,
    )

    assert not CategoryRule.objects.filter(pattern='wishful').exists()
    assert 'not a rule type' in response.content.decode()


def test_should_fall_back_to_the_default_priority_when_it_is_not_a_number(
    client: Client,
) -> None:
    bioinformatics = Domain.objects.get(slug='bioinformatics')

    client.post(
        RULES_URL,
        {
            'pattern': 'zzz-unique-pattern',
            'rule_type': CategoryRuleType.KEYWORD,
            'domain': str(bioinformatics.pk),
            'priority': 'soon',
        },
        **HTMX_HEADERS,
    )

    assert CategoryRule.objects.get(pattern='zzz-unique-pattern').priority == 100


def test_should_delete_a_category_rule_when_an_admin_removes_it(client: Client) -> None:
    rule = _rule('obsolete')

    client.post(f'/admin/rules/{rule.pk}/delete', **HTMX_HEADERS)

    assert not CategoryRule.objects.filter(pk=rule.pk).exists()


def test_should_recategorise_packages_when_an_admin_runs_it_from_the_screen(
    client: Client,
) -> None:
    package = _package('samtools', domain_slug=UNCATEGORISED_DOMAIN_SLUG)
    _rule('samtools', domain_slug='bioinformatics')

    response = client.post(RECATEGORISE_URL, **HTMX_HEADERS)

    package.refresh_from_db()
    assert package.domain.slug == 'bioinformatics'
    assert 'recategorised 1' in response.content.decode()


# --------------------------------------------------------------------------
# query counts — no N+1 across roots, events or requests
# --------------------------------------------------------------------------


def test_should_not_query_per_root_event_or_request_when_the_screen_grows(
    client: Client, admin_user: User
) -> None:
    small_root = _root('/small/modules')
    _event(small_root)
    _software_request(admin_user, name='one')
    client.get(SCAN_URL)  # warm the shared counts cache
    baseline = _query_count(lambda: client.get(SCAN_URL))

    for index in range(6):
        root = _root(f'/root-{index}/modules', kind=SoftwareKind.MODULE)
        _event(root, description=f'pkg-{index}/1.0')
        _event(root, description=f'pkg-{index}/2.0', kind=ChangeEventKind.UPDATED)
        _software_request(admin_user, name=f'req-{index}')

    grown = _query_count(lambda: client.get(SCAN_URL))

    assert grown == baseline


def test_should_render_the_screen_within_a_fixed_query_budget(
    client: Client, seeded: ScanRoot
) -> None:
    """A literal, not a constant imported from the view.

    The number is only worth asserting if changing the view's query plan
    breaks this test, which it cannot do if the view supplies the expected
    value itself.
    """
    # Warm the shared counts cache — only that. The session's cache entry is
    # already warm before the first render (`force_login` saves the session,
    # and `cached_db.save` writes the cache), which is why the warmed budget
    # sits exactly the cached count queries below a cold render, no more.
    client.get(SCAN_URL)

    assert _query_count(lambda: client.get(SCAN_URL)) == SCREEN_QUERY_BUDGET


# --------------------------------------------------------------------------
# working without htmx, and the edges
# --------------------------------------------------------------------------


def test_should_do_nothing_when_editing_a_root_that_no_longer_exists(client: Client) -> None:
    """A stale edit form is a no-op, never a 500 or a resurrected row."""
    response = client.post('/admin/scan/roots/999999', {'path': '/gone'}, **HTMX_HEADERS)

    assert response.status_code == 200
    assert not ScanRoot.objects.filter(path='/gone').exists()


def test_should_refuse_a_path_too_long_for_the_column(client: Client) -> None:
    over_long = '/' + 'x' * 600

    response = client.post(
        ROOT_CREATE_URL, {'path': over_long, 'kind': SoftwareKind.MODULE}, **HTMX_HEADERS
    )

    assert not ScanRoot.objects.filter(path=over_long).exists()
    assert 'too long' in response.content.decode()


def test_should_carry_a_validation_error_back_in_the_url_when_htmx_is_absent(
    client: Client,
) -> None:
    response = client.post(ROOT_CREATE_URL, {'path': 'relative', 'kind': SoftwareKind.MODULE})

    assert response.status_code == 302
    assert 'error=' in response['Location']


def test_should_redirect_with_the_rules_panel_open_when_a_rule_is_added_without_htmx(
    client: Client,
) -> None:
    bioinformatics = Domain.objects.get(slug='bioinformatics')

    response = client.post(
        RULES_URL,
        {
            'pattern': 'plain-form-rule',
            'rule_type': CategoryRuleType.KEYWORD,
            'domain': str(bioinformatics.pk),
        },
    )

    assert response.status_code == 302
    assert response['Location'] == f'{SCAN_URL}?rules=1'
    assert CategoryRule.objects.filter(pattern='plain-form-rule').exists()


def test_should_redirect_with_the_rules_panel_open_when_a_rule_is_deleted_without_htmx(
    client: Client,
) -> None:
    rule = _rule('obsolete')

    response = client.post(f'/admin/rules/{rule.pk}/delete')

    assert response['Location'] == f'{SCAN_URL}?rules=1'
    assert not CategoryRule.objects.filter(pk=rule.pk).exists()


def test_should_redirect_with_the_rules_panel_open_when_recategorise_runs_without_htmx(
    client: Client,
) -> None:
    package = _package('samtools', domain_slug=UNCATEGORISED_DOMAIN_SLUG)
    _rule('samtools', domain_slug='bioinformatics')

    response = client.post(RECATEGORISE_URL)

    assert response['Location'] == f'{SCAN_URL}?rules=1'
    package.refresh_from_db()
    assert package.domain.slug == 'bioinformatics'


def test_should_redirect_back_to_the_screen_when_rescan_runs_without_htmx(
    client: Client,
) -> None:
    root = _root('/idia/software/modules')

    response = client.post(RESCAN_URL)

    assert response['Location'] == SCAN_URL
    root.refresh_from_db()
    assert root.status == ScanRootStatus.QUEUED


# --------------------------------------------------------------------------
# Domains — the other half of the Category mapping panel.
#
# Until these routes existed, a `Domain` could only be created by a data
# migration: `0003_seed_default_domains` seeds the design's six and nothing
# else in the codebase creates one, with `django.contrib.admin` installed but
# never mounted. So the screen could say which names land in Bioinformatics
# but not that Bioinformatics exists.
#
# The gates themselves come from `ADMIN_ROUTES` above.
# --------------------------------------------------------------------------


def _domain_url(domain: Domain) -> str:
    return f'/admin/domains/{domain.pk}'


def _uncategorised() -> Domain:
    return Domain.objects.get(slug=UNCATEGORISED_DOMAIN_SLUG)


def _domain_row(body: str, slug: str) -> str:
    """One `data-domain-row` element, sliced to the start of the next row."""
    start = body.index(f'data-domain-row="{slug}"')
    rest = body[start:]
    next_row = rest.find('data-domain-row="', 1)
    end = rest.index('admin-domain--add') if next_row == -1 else next_row
    return rest[:end]


# ---- create -------------------------------------------------------------


def test_should_create_a_domain_when_an_admin_adds_one(client: Client) -> None:
    client.post(DOMAIN_CREATE_URL, {'name': 'Statistics', 'display_order': '7'}, **HTMX_HEADERS)

    created = Domain.objects.get(name='Statistics')
    assert created.slug == 'statistics'
    assert created.display_order == 7


def test_should_derive_the_slug_from_the_name_when_a_domain_is_created(client: Client) -> None:
    client.post(
        DOMAIN_CREATE_URL, {'name': 'Earth & Climate', 'display_order': '2'}, **HTMX_HEADERS
    )

    assert Domain.objects.get(name='Earth & Climate').slug == 'earth-climate'


def test_should_default_the_display_order_when_it_is_not_a_number(client: Client) -> None:
    client.post(DOMAIN_CREATE_URL, {'name': 'Statistics', 'display_order': 'soon'}, **HTMX_HEADERS)

    assert Domain.objects.get(name='Statistics').display_order == 0


def test_should_refuse_a_domain_with_no_name(client: Client) -> None:
    response = client.post(DOMAIN_CREATE_URL, {'name': '   '}, **HTMX_HEADERS)

    assert 'needs a name' in response.content.decode()
    assert not Domain.objects.exclude(slug__in=[slug for _, slug in DEFAULT_DOMAINS]).exists()


def test_should_refuse_a_domain_whose_slug_collides_with_an_existing_one(client: Client) -> None:
    # `Radio Astronomy` is a distinct *name* from the seeded `Radio astronomy`,
    # so the unique constraint on `name` does not catch this — only the slug does.
    response = client.post(DOMAIN_CREATE_URL, {'name': 'Radio Astronomy'}, **HTMX_HEADERS)

    assert 'already exists' in response.content.decode()
    assert not Domain.objects.filter(name='Radio Astronomy').exists()


def test_should_refuse_a_domain_whose_name_cannot_become_a_slug(client: Client) -> None:
    # `slugify('数学')` is '', and a blank slug is unusable as URL state.
    response = client.post(DOMAIN_CREATE_URL, {'name': '数学'}, **HTMX_HEADERS)

    assert 'URL slug' in response.content.decode()
    assert not Domain.objects.filter(name='数学').exists()


# ---- edit ---------------------------------------------------------------


def test_should_rename_a_domain_without_changing_its_slug_when_an_admin_edits_it(
    client: Client,
) -> None:
    """The slug is frozen for life, and a shared catalog URL is why.

    `?domain=<slug>` is URL state, and `views_catalog._resolve_domain_slug`
    silently drops a slug that no longer exists — so a slug rename would
    quietly degrade every bookmarked link into "nothing selected".
    """
    domain = Domain.objects.get(slug='bioinformatics')

    client.post(
        _domain_url(domain), {'name': 'Life sciences', 'display_order': '1'}, **HTMX_HEADERS
    )

    domain.refresh_from_db()
    assert domain.name == 'Life sciences'
    assert domain.slug == 'bioinformatics'


def test_should_reposition_a_domain_when_an_admin_changes_its_display_order(
    client: Client,
) -> None:
    domain = Domain.objects.get(slug='bioinformatics')

    client.post(_domain_url(domain), {'name': domain.name, 'display_order': '99'}, **HTMX_HEADERS)

    domain.refresh_from_db()
    assert domain.display_order == 99


def test_should_rename_uncategorised_when_an_admin_edits_it(client: Client) -> None:
    # Only *deletion* is protected: every code lookup goes by slug, and the
    # slug is never editable, so the display name is safe to change.
    domain = _uncategorised()

    client.post(_domain_url(domain), {'name': 'Needs triage', 'display_order': '9'}, **HTMX_HEADERS)

    domain.refresh_from_db()
    assert domain.name == 'Needs triage'
    assert domain.slug == UNCATEGORISED_DOMAIN_SLUG


def test_should_refuse_a_rename_that_collides_with_another_domain(client: Client) -> None:
    domain = Domain.objects.get(slug='bioinformatics')

    response = client.post(_domain_url(domain), {'name': 'Radio astronomy'}, **HTMX_HEADERS)

    domain.refresh_from_db()
    assert 'already exists' in response.content.decode()
    assert domain.name == 'Bioinformatics'


def test_should_re_render_the_panel_unchanged_when_the_domain_id_is_unknown(
    client: Client,
) -> None:
    response = client.post('/admin/domains/99999', {'name': 'Whatever'}, **HTMX_HEADERS)

    assert response.status_code == 200
    assert not Domain.objects.filter(name='Whatever').exists()


# ---- delete -------------------------------------------------------------


def test_should_move_the_packages_to_uncategorised_when_a_domain_is_deleted(
    client: Client,
) -> None:
    domain = Domain.objects.get(slug='bioinformatics')
    package = _package('samtools', domain_slug='bioinformatics')

    client.post(f'{_domain_url(domain)}/delete', **HTMX_HEADERS)

    package.refresh_from_db()
    assert package.domain.slug == UNCATEGORISED_DOMAIN_SLUG
    assert not Domain.objects.filter(slug='bioinformatics').exists()


def test_should_delete_the_mapping_rules_when_their_domain_is_deleted(client: Client) -> None:
    domain = Domain.objects.get(slug='bioinformatics')
    rule = _rule('samtools', domain_slug='bioinformatics')

    client.post(f'{_domain_url(domain)}/delete', **HTMX_HEADERS)

    assert not CategoryRule.objects.filter(pk=rule.pk).exists()


def test_should_report_the_moved_package_count_when_a_domain_is_deleted(client: Client) -> None:
    domain = Domain.objects.get(slug='bioinformatics')
    for name in ('samtools', 'bcftools'):
        _package(name, domain_slug='bioinformatics')

    response = client.post(f'{_domain_url(domain)}/delete', **HTMX_HEADERS)

    body = response.content.decode()
    assert 'removed Bioinformatics' in body
    assert '2 packages moved' in body


def test_should_report_no_moved_packages_when_an_empty_domain_is_deleted(client: Client) -> None:
    domain = Domain.objects.get(slug='bioinformatics')

    response = client.post(f'{_domain_url(domain)}/delete', **HTMX_HEADERS)

    assert 'removed Bioinformatics' in response.content.decode()


def test_should_refuse_to_delete_uncategorised(client: Client) -> None:
    """Refused at the view, not merely by omitting the button.

    `ingest.py`, `recategorise.py` and `views_public.py` each look this row up
    by literal slug, so losing it turns the next scan into a `DoesNotExist`
    and nothing outside the seed migration puts it back.
    """
    domain = _uncategorised()

    response = client.post(f'{_domain_url(domain)}/delete', **HTMX_HEADERS)

    assert 'cannot be removed' in response.content.decode()
    assert Domain.objects.filter(slug=UNCATEGORISED_DOMAIN_SLUG).exists()


def test_should_re_render_the_panel_unchanged_when_deleting_an_unknown_domain(
    client: Client,
) -> None:
    before = Domain.objects.count()

    response = client.post('/admin/domains/99999/delete', **HTMX_HEADERS)

    assert response.status_code == 200
    assert Domain.objects.count() == before


# ---- the panel ----------------------------------------------------------


def test_should_list_the_domains_with_their_package_counts_when_the_panel_is_opened(
    client: Client,
) -> None:
    _package('samtools', domain_slug='bioinformatics')

    body = client.get(RULES_URL, **HTMX_HEADERS).content.decode()

    row = _domain_row(body, 'bioinformatics')
    assert 'value="Bioinformatics"' in row
    assert re.search(r'admin-domain__count">\s*1\s*<', row) is not None


def test_should_list_the_domains_in_display_order_when_the_panel_is_opened(
    client: Client,
) -> None:
    """Adding an aggregate makes this a GROUP BY query, and Django ignores
    `Meta.ordering` on those — the SQL came back with no ORDER BY at all, so
    the table rendered in whatever order Postgres returned. `display_order` is
    the column this panel lets an admin edit, so ignoring it made that control
    look broken.
    """
    bioinformatics = _bioinformatics()
    bioinformatics.display_order = 99
    bioinformatics.save(update_fields=['display_order'])

    body = client.get(RULES_URL, **HTMX_HEADERS).content.decode()

    rendered = re.findall(r'data-domain-row="([^"]+)"', body)
    assert rendered == [
        'radio-astronomy',
        'system',
        'languages-compilers',
        'ml-data-science',
        'workflow-utilities',
        UNCATEGORISED_DOMAIN_SLUG,
        'bioinformatics',
    ]


def test_should_render_no_remove_control_on_the_uncategorised_row(client: Client) -> None:
    body = client.get(RULES_URL, **HTMX_HEADERS).content.decode()

    row = _domain_row(body, UNCATEGORISED_DOMAIN_SLUG)
    assert 'admin_domain_delete' not in row
    assert '/delete' not in row
    assert 'admin-domain__protected' in row


def test_should_offer_a_new_domain_in_the_add_rule_form_when_one_is_created(
    client: Client,
) -> None:
    """One swap target is why this cannot go stale.

    Adding a domain re-renders the whole panel, so the rules table's domain
    select and the domains table above it are always built from the same read.
    """
    response = client.post(DOMAIN_CREATE_URL, {'name': 'Statistics'}, **HTMX_HEADERS)

    created = Domain.objects.get(name='Statistics')
    assert f'<option value="{created.pk}">Statistics</option>' in response.content.decode()


def test_should_refresh_the_uncategorised_count_out_of_band_when_a_domain_is_deleted(
    client: Client,
) -> None:
    domain = Domain.objects.get(slug='bioinformatics')
    _package('samtools', domain_slug='bioinformatics')

    response = client.post(f'{_domain_url(domain)}/delete', **HTMX_HEADERS)

    body = response.content.decode()
    assert 'admin-mapping-card' in body
    assert '1 package is uncategorised' in body


def test_should_reopen_the_panel_with_the_error_when_a_domain_post_arrives_without_htmx(
    client: Client,
) -> None:
    response = client.post(DOMAIN_CREATE_URL, {'name': ''})

    assert response.status_code == 302
    assert f'{views_admin.RULES_PARAM}=1' in response['Location']
    assert views_admin.ERROR_PARAM in response['Location']


# ---- validation ---------------------------------------------------------


class TestDomainInputValidation:
    """Two ordinary inputs reached Postgres as a 500 instead of a message.

    Both values come straight off a form: a name longer than
    `Domain.name`'s 100 characters raises `DataError`, and a negative
    `display_order` violates the `CHECK >= 0` that Postgres gives a
    `PositiveIntegerField`. Under htmx a 500 is worse than it looks — the
    swap never happens, so the panel does not update and the control simply
    appears dead, with no message anywhere saying why.

    The template's `min="0"` is a client-side hint, not a constraint; the
    route is reachable without it.

    This is also the standard the module already holds itself to elsewhere:
    `_validate_path` bounds its length "so an over-long path is refused in
    words on the screen rather than as a `DataError` 500", and `_create_rule`
    runs `full_clean()`.
    """

    def test_should_refuse_a_domain_name_too_long_to_store(self, client: Client) -> None:
        response = client.post(
            DOMAIN_CREATE_URL, {'name': 'D' * 101, 'display_order': '1'}, **HTMX_HEADERS
        )

        assert response.status_code == 200
        assert 'too long' in response.content.decode()
        assert not Domain.objects.filter(name='D' * 101).exists()

    def test_should_accept_a_domain_name_that_exactly_fills_the_column(
        self, client: Client
    ) -> None:
        # The bound must be the column's own, not one short of it.
        name = 'D' * 100

        client.post(DOMAIN_CREATE_URL, {'name': name, 'display_order': '1'}, **HTMX_HEADERS)

        assert Domain.objects.filter(name=name).exists()

    def test_should_refuse_a_negative_display_order_when_creating(self, client: Client) -> None:
        response = client.post(
            DOMAIN_CREATE_URL, {'name': 'Statistics', 'display_order': '-1'}, **HTMX_HEADERS
        )

        assert response.status_code == 200
        assert 'display order' in response.content.decode().lower()
        assert not Domain.objects.filter(name='Statistics').exists()

    def test_should_refuse_a_negative_display_order_when_editing(self, client: Client) -> None:
        domain = Domain.objects.get(slug='bioinformatics')

        response = client.post(
            _domain_url(domain), {'name': domain.name, 'display_order': '-5'}, **HTMX_HEADERS
        )

        assert response.status_code == 200
        domain.refresh_from_db()
        assert domain.display_order >= 0

    def test_should_refuse_a_rename_too_long_to_store(self, client: Client) -> None:
        domain = Domain.objects.get(slug='bioinformatics')

        response = client.post(
            _domain_url(domain), {'name': 'D' * 101, 'display_order': '1'}, **HTMX_HEADERS
        )

        assert response.status_code == 200
        domain.refresh_from_db()
        assert domain.name == 'Bioinformatics'

    def test_should_allow_a_rename_whose_slug_would_collide_with_another_domain(
        self, client: Client
    ) -> None:
        """On a rename the slug is frozen, so a slug clash cannot happen.

        Checking it anyway refuses a legitimate rename and explains it with a
        message that is simply untrue — "Radio Astronomy already exists" when
        no domain has that name, and when nothing about the renamed domain's
        slug would change. The *name* still has to be unique; that is the
        constraint that actually exists.
        """
        domain = Domain.objects.get(slug='bioinformatics')

        client.post(
            _domain_url(domain), {'name': 'Radio Astronomy', 'display_order': '1'}, **HTMX_HEADERS
        )

        domain.refresh_from_db()
        assert domain.name == 'Radio Astronomy'
        assert domain.slug == 'bioinformatics'

    def test_should_still_refuse_a_rename_onto_another_domains_name(self, client: Client) -> None:
        domain = Domain.objects.get(slug='bioinformatics')
        taken = Domain.objects.exclude(pk=domain.pk).first()
        assert taken is not None

        response = client.post(
            _domain_url(domain), {'name': taken.name, 'display_order': '1'}, **HTMX_HEADERS
        )

        assert 'already exists' in response.content.decode()
        domain.refresh_from_db()
        assert domain.name == 'Bioinformatics'


class TestDomainRemovalIsConfirmed:
    """Removing a domain is the first genuinely destructive control here.

    A scan root can only be disabled; a mapping rule is one row to retype.
    This deletes the domain's `CategoryRule` rows via `CASCADE` and moves
    every package it held to Uncategorised — a delete-then-recreate is not a
    round trip, as the design spec's own "Known consequences" says. Yet the
    button sat one click away, on a visually uniform row, directly beside
    `save`, reading `remove` on every row with nothing naming which.

    `hx-confirm` is a native `confirm()`: no animation, no new dependency,
    consistent with a design whose only motion is two transient labels.
    """

    def test_should_confirm_before_removing_a_domain(self, client: Client) -> None:
        body = client.get(RULES_URL, **HTMX_HEADERS).content.decode()

        row = _domain_row(body, 'bioinformatics')
        assert 'hx-confirm' in row

    def test_should_name_the_domain_and_its_cost_in_the_confirmation(self, client: Client) -> None:
        # A confirmation that does not say what is about to be lost is a
        # keystroke, not a decision.
        _package('samtools', domain_slug='bioinformatics')

        body = client.get(RULES_URL, **HTMX_HEADERS).content.decode()

        row = _domain_row(body, 'bioinformatics')
        assert 'Bioinformatics' in row
        assert 'Uncategorised' in row

    def test_should_give_each_removal_button_a_name_that_says_which_row(
        self, client: Client
    ) -> None:
        # Every button read `remove`, so a screen-reader user tabbing the
        # table hears the same word on every row with nothing to tell them
        # apart — on the one control that cannot be undone.
        body = client.get(RULES_URL, **HTMX_HEADERS).content.decode()

        row = _domain_row(body, 'bioinformatics')
        assert 'aria-label="remove Bioinformatics"' in row

    def test_should_give_each_domain_input_a_name_that_says_which_row(self, client: Client) -> None:
        body = client.get(RULES_URL, **HTMX_HEADERS).content.decode()

        row = _domain_row(body, 'bioinformatics')
        assert 'aria-label="Bioinformatics name"' in row
        assert 'aria-label="Bioinformatics display order"' in row

    def test_should_not_offer_a_confirmation_for_the_domain_that_cannot_be_removed(
        self, client: Client
    ) -> None:
        body = client.get(RULES_URL, **HTMX_HEADERS).content.decode()

        row = _domain_row(body, UNCATEGORISED_DOMAIN_SLUG)
        assert 'hx-confirm' not in row
