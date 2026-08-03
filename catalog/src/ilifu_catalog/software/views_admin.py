"""The admin scan-configuration screen — screen 4 of the handoff design.

Purpose, verbatim from the handoff: "the one thing only staff can supply —
where to scan — plus proof the scanner is working."

## The gate

Every route in this module is wrapped in
`accounts.permissions.admin_required`, the project's single definition of
who counts as a software admin (`ilifu-software-admin` group membership,
synced from the OIDC claim on every login). Nothing here re-implements that
check, and nothing relies on a route merely being un-linked from the rest of
the app: a signed-in ordinary user who types any of these URLs gets a 403.
`test_admin_screen.py` walks `ADMIN_ROUTES` and asserts that for each route
by name, so a route added without the decorator fails the suite.

Every route that changes anything is additionally `require_POST`, *inside*
the gate so the gate still answers first. That is not tidiness: Django's
`CsrfViewMiddleware` exempts safe methods by design, so a mutating view
that answers `GET` has no CSRF protection at all. Without it, an admin who
merely loads a page carrying `<img src="…/admin/rules/7/delete">`
silently deletes a mapping rule, re-queues every scan root, or kicks off a
full recategorise, cross-site and with no token in sight.
`test_admin_screen.py` walks `ADMIN_ROUTES` for this too, asserting that
every route marked mutating answers 405 to a signed-in admin's GET *and*
that the database is unchanged afterwards.

## Proof, not decoration

The screen's second half of its purpose — *proof the scanner is working* —
only means anything if everything on it is real. Three consequences shape
this module:

1. **The log is `ChangeEvent` rows and nothing else.** The design's sample
   log tells a nice story (inotify fired, `prepend_path` parsed, 12 binaries
   indexed, a digest changed, a permissions warning). None of that is
   recoverable from what this system records, so the log renders the change
   events the ingest diff engine actually wrote, and says so plainly when
   there are none. A fabricated log on the screen whose job is to prove the
   pipeline works is worse than an empty one.
2. **Two numbers are refused outright.** The design's sidebar shows a
   *full rescan ~19 min* estimate and the watcher line ends *0 failed*.
   Nothing in this system times a scan (the snapshot contract carries
   `scanned_at`, never a duration) and nothing records a failed scan job at
   all — a collector that dies mid-scan simply never uploads. Both are
   rendered as unmeasured rather than guessed. What *can* be counted
   honestly is substituted in the second case: roots currently unreadable.
3. **"running" became evidence-based.** The server cannot observe the
   collector's watchdog process — see "Why rescan cannot start a scan"
   below — so the status word is derived from the freshest snapshot that
   actually landed: `receiving scans`, `no recent scans`, `awaiting first
   scan`, or `no roots configured`.

## Why `rescan all` cannot start a scan

The collector runs on a cluster login node and *pushes* snapshots to the
ingest API (see the repository README's architecture diagram: the collector
never touches the database, Django never touches cluster storage, and the
only direction of traffic is collector → server). There is no channel from
the server back to the collector, so no button on this screen can make a
scan happen.

What the button does instead is real and visible: it flags every enabled
root `QUEUED`, which the roots tables immediately show and which
`ingest.py`'s `_stamp_scan_root` clears back to `HEALTHY` the moment that
root's next snapshot lands. So "queued ✓" is the literal truth — the roots
are queued — and the card says in as many words that the collector uploads
on its own schedule. See the NOTE on `admin_rescan`.

## Where the numbers come from

Every list on the screen is fetched once, whole, and sliced in Python:
`_root_rows` fetches all `ScanRoot`s and derives the two tables, the
unreadable count, the freshest scan and "roots scanned today" from that one
list; the log and the request queue each select their related row in the
same query. Query count is therefore constant in the number of roots,
events and requests, which `test_admin_screen.py` asserts directly by
rendering the screen twice against different amounts of data.
"""

from __future__ import annotations

import datetime as dt
import io
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Final
from urllib.parse import urlencode

from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import connection, transaction
from django.db.models import Count, Q
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.template.defaultfilters import filesizeformat
from django.urls import reverse
from django.utils import timezone
from django.utils.text import slugify
from django.utils.timesince import timesince
from django.views.decorators.http import require_POST

from ilifu_catalog.accounts.permissions import admin_required
from ilifu_catalog.header import header_display_name, signed_in_header_context
from ilifu_catalog.requests_app.models import RequestStatus, SoftwareRequest
from ilifu_catalog.software.models import (
    UNCATEGORISED_DOMAIN_SLUG,
    Binary,
    CategoryRule,
    CategoryRuleType,
    ChangeEvent,
    ChangeEventKind,
    Domain,
    ManPage,
    Package,
    ScanRoot,
    ScanRootStatus,
    SoftwareKind,
    Version,
)

# `views_catalog` owns the authenticated app shell's header — the stats line
# and the avatar initials. Imported rather than recomputed for the same
# reason `requests_app.views` imports them: three screens of one app must
# never disagree about how many packages are indexed or how a username
# abbreviates.
from ilifu_catalog.software.views_catalog import (
    _index_stats,
    _initials,
    index_counts,
    is_htmx,
)
from ilifu_catalog.support import docs_url
from ilifu_catalog.theming import theme_for_request

#: URL name of this screen. Every redirect out of a POST resolves it rather
#: than repeating the path.
ADMIN_SCAN_ROUTE: Final[str] = 'admin_scan'

#: NOTE: the environment variable that decides who sees this screen, named in
#: the title row so an admin can tell where their own access comes from. This
#: is a documented deviation from the handoff spec, which puts "keycloak
#: group: <name>" in that slot; admin no longer comes from a group claim — the
#: realm sends none — so the spec's copy would be false, and pointing at SSO
#: would send an operator to the wrong system.
ADMIN_ALLOW_LIST_VAR: Final[str] = 'ILIFU_ADMIN_EMAILS'

#: How recently a snapshot must have landed for the watcher to count as
#: delivering. Longer than any plausible collector schedule (`watch` rescans
#: within seconds of a change; a cron'd `scan` typically runs nightly), so
#: crossing it means something is genuinely wrong rather than merely quiet.
WATCHER_FRESH_WINDOW: Final[dt.timedelta] = dt.timedelta(hours=26)

#: Rows of the watcher log. The design draws six; this keeps a little more
#: history without turning the card into a scrollback buffer.
LOG_LIMIT: Final[int] = 12

#: Rows of the request queue card. The design draws three.
QUEUE_LIMIT: Final[int] = 12

#: Query-string flag that opens the category-rules panel on a full page
#: load, so `edit mapping rules →` works without htmx and the opened panel
#: survives being pasted into a ticket.
RULES_PARAM: Final[str] = 'rules'

#: Query-string key a non-htmx POST redirects its validation error back in.
ERROR_PARAM: Final[str] = 'error'

#: Mirrors `ScanRoot.path`'s `max_length`. Checked here so an over-long path
#: is refused in words on the screen rather than as a `DataError` 500.
_MAX_PATH_LENGTH: Final[int] = 500

#: Colour token per `ScanRootStatus`, matching the design's dot and status
#: text: healthy accent, queued warn, unreadable err.
_STATUS_TOKEN: Final[dict[str, str]] = {
    ScanRootStatus.HEALTHY: 'accent',
    ScanRootStatus.QUEUED: 'warn',
    ScanRootStatus.UNREADABLE: 'err',
}

#: Colour token per request status, matching `requests_app.views`' own
#: sidebar mapping so one request never wears two different colours on two
#: screens.
_REQUEST_BADGE_TOKEN: Final[dict[str, str]] = {
    RequestStatus.NEW: 'accent',
    RequestStatus.ACCEPTED: 'accent',
    RequestStatus.BUILDING: 'warn',
    RequestStatus.INSTALLED: 'accent',
    RequestStatus.DECLINED: 'err',
}

#: An added or updated package is the pipeline visibly working, so it takes
#: the design's accent "indexing line" treatment; a removal is the line an
#: admin needs to notice, so it takes the warning treatment.
_LOG_TONE: Final[dict[str, str]] = {
    ChangeEventKind.ADDED: 'accent',
    ChangeEventKind.UPDATED: 'accent',
    ChangeEventKind.REMOVED: 'warn',
}

#: Shown in place of a number this system cannot measure. See the module
#: docstring's "Two numbers are refused outright".
UNMEASURED: Final[str] = 'not measured'

_TEMPLATE_SCREEN: Final[str] = 'software/admin_scan.html'
_TEMPLATE_ROOTS: Final[str] = 'software/partials/admin/_roots_section.html'
_TEMPLATE_RESCAN: Final[str] = 'software/partials/admin/rescan_response.html'
_TEMPLATE_QUEUE: Final[str] = 'software/partials/admin/_queue_card.html'
_TEMPLATE_RULES: Final[str] = 'software/partials/admin/_rules_panel.html'
_TEMPLATE_RULES_RESPONSE: Final[str] = 'software/partials/admin/rules_response.html'


# --------------------------------------------------------------------------
# view models
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class RootRow:
    """One row of a MODULE ROOTS / CONTAINER ROOTS table."""

    id: int
    path: str
    count_label: str
    status_label: str
    status_token: str
    enabled: bool


@dataclass(frozen=True)
class LogLine:
    """One line of the watcher log — always a real `ChangeEvent`."""

    stamp: str
    message: str
    tone: str


@dataclass(frozen=True)
class Watcher:
    """The watcher card's status line and its log."""

    state: str
    token: str
    detail: str
    log: tuple[LogLine, ...]


@dataclass(frozen=True)
class IndexStat:
    """One `label: value` row of the INDEX card. `measured` dims the unknowns."""

    label: str
    value: str
    measured: bool


@dataclass(frozen=True)
class QueueRow:
    """One row of the REQUEST QUEUE card, with what triage needs to act on it."""

    id: int
    status: str
    badge_token: str
    name: str
    version: str
    requester: str
    admin_note: str
    support_notified: bool


@dataclass(frozen=True)
class RuleRow:
    """One row of the category-mapping rules panel."""

    id: int
    pattern: str
    rule_type: str
    domain_name: str
    priority: int


@dataclass(frozen=True)
class DomainRow:
    """One row of the Domains table above the mapping rules.

    `deletable` decides whether the row renders a remove control. It is a
    marker, not the gate — `admin_domain_delete` refuses `Uncategorised`
    independently, whatever reaches the template.
    """

    id: int
    slug: str
    name: str
    display_order: int
    package_count: int
    deletable: bool


# --------------------------------------------------------------------------
# routes
# --------------------------------------------------------------------------


@admin_required
def admin_scan(request: HttpRequest) -> HttpResponse:
    """The whole screen. Admin-gated; see the module docstring's "The gate"."""
    rules_open = request.GET.get(RULES_PARAM, '') != ''
    # One `ScanRoot` fetch feeds both the tables and the watcher's status
    # line — they are two views of the same list, not two questions.
    roots = _all_roots()
    context: dict[str, object] = {
        'theme': theme_for_request(request),
        # Names the environment variable, not the `auth.Group` it writes and
        # not the addresses in it. An admin reading this screen needs to know
        # *where* their own access comes from — the answer is now "a deploy",
        # not "ask SSO" — and listing the addresses would put the one thing
        # this app deliberately never stores onto a rendered page.
        'admin_allow_list_var': ADMIN_ALLOW_LIST_VAR,
        'rules_open': rules_open,
        **_header_context(request),
        **_roots_context(error=request.GET.get(ERROR_PARAM, ''), roots=roots),
        **_watcher_context(roots=roots),
        **_index_context(),
        **_queue_context(),
        **_mapping_context(),
    }
    if rules_open:
        context.update(_rules_context())
    return render(request, _TEMPLATE_SCREEN, context)


@admin_required
@require_POST
def admin_scan_root_create(request: HttpRequest) -> HttpResponse:
    """Add a real `ScanRoot` the collector can then be pointed at."""
    kind = request.POST.get('kind', '')
    error = _validate_kind(kind) or _validate_path(request.POST.get('path', ''))
    if not error:
        ScanRoot.objects.create(
            path=_normalise_path(request.POST.get('path', '')),
            kind=kind,
            # A root nobody has scanned yet is queued, not healthy: healthy
            # is a claim about a scan that has happened, and `ingest.py` is
            # the only thing entitled to make it.
            status=ScanRootStatus.QUEUED,
        )
    return _respond(request, _TEMPLATE_ROOTS, _roots_context(error=error), error=error)


@admin_required
@require_POST
def admin_scan_root_update(request: HttpRequest, root_id: int) -> HttpResponse:
    """Edit a root's path, or enable/disable it.

    `enabled` follows HTML checkbox semantics: absent means unticked, which
    is what lets one form both enable and disable a root without a second
    control that could disagree with the first.
    """
    root = ScanRoot.objects.filter(pk=root_id).first()
    if root is None:
        return _respond(request, _TEMPLATE_ROOTS, _roots_context(), error='')

    path = request.POST.get('path', '')
    error = _validate_path(path, exclude_id=root.pk)
    if not error:
        root.path = _normalise_path(path)
        root.enabled = request.POST.get('enabled', '') != ''
        root.save(update_fields=['path', 'enabled'])
    return _respond(request, _TEMPLATE_ROOTS, _roots_context(error=error), error=error)


@admin_required
@require_POST
def admin_rescan(request: HttpRequest) -> HttpResponse:
    """Flag every enabled root for rescan."""
    # NOTE: this cannot start a scan, and deliberately does not pretend to.
    # The collector runs on a cluster login node and pushes snapshots to the
    # ingest API; there is no channel from the server back to it (see the
    # module docstring, "Why `rescan all` cannot start a scan"). Marking the
    # roots QUEUED is the whole of what this server can honestly do: it is
    # real state, the roots tables show it immediately, and `ingest.py`'s
    # `_stamp_scan_root` clears it back to HEALTHY when that root's next
    # snapshot lands — so the flag also doubles as "this root has not been
    # re-scanned since I asked". The card says as much in its own copy
    # rather than leaving the button to imply more than it does. Wire this
    # to a real job the day the collector grows a control channel (a poll
    # endpoint it asks "should I rescan?", or a queue it subscribes to);
    # nothing else on this screen has to change when that happens.
    ScanRoot.objects.filter(enabled=True).exclude(status=ScanRootStatus.QUEUED).update(
        status=ScanRootStatus.QUEUED
    )
    roots = _all_roots()
    context = {**_watcher_context(roots=roots), **_roots_context(roots=roots)}
    return _respond(request, _TEMPLATE_RESCAN, context, error='')


@admin_required
@require_POST
def admin_request_update(request: HttpRequest, request_id: int) -> HttpResponse:
    """Move one `SoftwareRequest` through the queue and record `admin_note`.

    An unrecognised status is ignored rather than saved: the five values are
    a closed set (`RequestStatus`), and a request silently parked in a state
    no screen renders is worse than a no-op. `admin_note` is only written
    when the field is actually present in the POST, so a control that only
    changes status cannot blank a note somebody wrote.
    """
    software_request = SoftwareRequest.objects.select_related('user').filter(pk=request_id).first()
    if software_request is not None:
        updated: list[str] = []
        status = request.POST.get('status', '')
        if status in RequestStatus.values:
            software_request.status = status
            updated.append('status')
        if 'admin_note' in request.POST:
            software_request.admin_note = request.POST['admin_note'].strip()
            updated.append('admin_note')
        if updated:
            software_request.save(update_fields=updated)
    return _respond(request, _TEMPLATE_QUEUE, _queue_context(), error='')


@admin_required
def admin_category_rules(request: HttpRequest) -> HttpResponse:
    """The category-mapping panel: list the rules (GET), or add one (POST).

    `CategoryRule.clean()` is what rejects an uncompilable regex — called
    here through `full_clean()` rather than re-implemented, so the screen
    and a management command that writes a rule cannot disagree about what
    a valid pattern is.
    """
    error = ''
    if request.method == 'POST':
        error = _create_rule(request)
    if request.method == 'POST' and not is_htmx(request):
        return _redirect_to_screen(error=error, rules_open=True)
    template = _TEMPLATE_RULES_RESPONSE if request.method == 'POST' else _TEMPLATE_RULES
    return render(request, template, {**_rules_context(error=error), **_mapping_context()})


@admin_required
@require_POST
def admin_category_rule_delete(request: HttpRequest, rule_id: int) -> HttpResponse:
    """Retire one mapping rule."""
    CategoryRule.objects.filter(pk=rule_id).delete()
    if not is_htmx(request):
        return _redirect_to_screen(error='', rules_open=True)
    return render(request, _TEMPLATE_RULES_RESPONSE, {**_rules_context(), **_mapping_context()})


@admin_required
@require_POST
def admin_domain_create(request: HttpRequest) -> HttpResponse:
    """Add a `Domain`.

    Until this existed a domain could only be created by a data migration:
    `0003_seed_default_domains` seeds the design's six and nothing else in the
    codebase creates one, with `django.contrib.admin` installed but never
    mounted. So the screen could say which names land in Bioinformatics but not
    that Bioinformatics exists.
    """
    name = request.POST.get('name', '').strip()
    raw_display_order = request.POST.get('display_order', '')
    error = _validate_domain_name(name) or _validate_display_order(raw_display_order)
    if not error:
        Domain.objects.create(
            name=name, slug=slugify(name), display_order=_as_int(raw_display_order)
        )
    return _respond_domains(request, error=error)


@admin_required
@require_POST
def admin_domain_update(request: HttpRequest, domain_id: int) -> HttpResponse:
    """Rename a domain, or move it in the display order.

    The slug is deliberately not editable. `?domain=<slug>` is URL state that
    `HX-Push-Url` publishes, and `views_catalog._resolve_domain_slug` silently
    drops a slug that no longer exists — so renaming one would quietly degrade
    every shared or bookmarked catalog link into "nothing selected", with
    nothing anywhere saying why.

    That is also what makes renaming `Uncategorised` safe: `ingest.py`,
    `recategorise.py` and `views_public.py` all find it by slug, so only its
    deletion needs protecting.
    """
    domain = Domain.objects.filter(pk=domain_id).first()
    if domain is None:
        return _respond_domains(request, error='')

    name = request.POST.get('name', '').strip()
    raw_display_order = request.POST.get('display_order', '')
    # `check_slug=False`: the slug is frozen on a rename, so a slug clash is
    # not a thing that can happen — and checking anyway refuses a legitimate
    # rename while explaining it with a message that is simply untrue.
    error = _validate_domain_name(
        name, exclude_id=domain.pk, check_slug=False
    ) or _validate_display_order(raw_display_order)
    if not error:
        domain.name = name
        domain.display_order = _as_int(raw_display_order)
        domain.save(update_fields=['name', 'display_order'])
    return _respond_domains(request, error=error)


@admin_required
@require_POST
def admin_domain_delete(request: HttpRequest, domain_id: int) -> HttpResponse:
    """Remove a domain, moving any packages it holds to `Uncategorised`.

    Reassigning first is what avoids `Package.domain`'s `PROTECT` entirely,
    rather than reporting it as an error the admin then has to work around by
    hand one package at a time. The triage bucket is where they belong in the
    meantime, and the catalog screen's `categorise as` control is how they get
    re-homed.

    The domain's `CategoryRule` rows go with it — `CategoryRule.domain` is
    `CASCADE`, and a rule pointing at a domain that no longer exists would mean
    nothing. It does mean a delete-then-recreate is not a round trip, so the
    summary line says what went.
    """
    domain = Domain.objects.filter(pk=domain_id).first()
    if domain is None:
        return _respond_domains(request, error='')
    if domain.slug == UNCATEGORISED_DOMAIN_SLUG:
        # Refused here rather than merely by omitting the button: three modules
        # look this row up by literal slug, so losing it turns the next scan
        # into a DoesNotExist and nothing outside the seed migration puts it
        # back.
        return _respond_domains(request, error=f'{domain.name} cannot be removed.')

    with transaction.atomic():
        moved = Package.objects.filter(domain=domain).update(
            domain=Domain.objects.get(slug=UNCATEGORISED_DOMAIN_SLUG)
        )
        name = domain.name
        domain.delete()

    noun = 'package' if moved == 1 else 'packages'
    return _respond_domains(
        request, error='', summary=f'removed {name}; {moved} {noun} moved to Uncategorised'
    )


def _validate_domain_name(name: str, *, exclude_id: int = 0, check_slug: bool = True) -> str:
    """Return an error message for `name`, or '' when it is usable.

    `check_slug` is off for a rename. A domain's slug is derived once and
    frozen, so on an edit nothing about the slug can change — and checking it
    anyway refuses a rename whose *name* is free purely because some other
    domain already slugifies the same way, with a message ("X already
    exists") describing a collision that would never have occurred.
    """
    if not name:
        return 'A domain needs a name.'
    # Bounded here rather than left to Postgres, matching `_validate_path`:
    # over the column length this is a `DataError` 500, and under htmx a 500
    # swaps nothing, so the form appears to do nothing at all.
    name_max_length = Domain._meta.get_field('name').max_length
    if name_max_length is not None and len(name) > name_max_length:
        return 'That name is too long to store.'

    clashes = Domain.objects.filter(name=name)
    if check_slug:
        slug = slugify(name)
        if not slug:
            # `slugify('C++')` is 'c', but `slugify('数学')` is '' — and a blank
            # slug cannot be used as URL state.
            return f'{name} cannot be used as a URL slug.'
        clashes = Domain.objects.filter(Q(name=name) | Q(slug=slug))
    if clashes.exclude(pk=exclude_id).exists():
        return f'{name} already exists.'
    return ''


def _validate_display_order(raw: str) -> str:
    """Reject a display order Postgres would reject, in words.

    `Domain.display_order` is a `PositiveIntegerField`, which carries a
    `CHECK >= 0` — so a negative value is an `IntegrityError` 500 rather than
    a message. The template's `min="0"` is a client-side hint on a route that
    is reachable without it.

    A non-numeric value stays a 0 default rather than an error: the field is
    a spinner whose empty state is ordinary, and `_as_int` has always read it
    that way.
    """
    stripped = raw.strip()
    if stripped and _as_int(stripped) < 0:
        return 'A display order cannot be negative.'
    return ''


def _respond_domains(request: HttpRequest, *, error: str, summary: str = '') -> HttpResponse:
    """Re-render the mapping panel, plus the sidebar card out of band.

    The whole panel, not just the domains table: adding or removing a domain
    changes what the add-rule form's domain select offers, and a delete moves
    packages into `Uncategorised`, which moves the count the card reports. One
    swap target is what stops the two tables disagreeing about what exists —
    the same argument `_roots_section.html` makes for its own two tables.
    """
    if not is_htmx(request):
        return _redirect_to_screen(error=error, rules_open=True)
    context = {
        **_rules_context(domain_error=error, domain_summary=summary),
        **_mapping_context(),
    }
    return render(request, _TEMPLATE_RULES_RESPONSE, context)


@admin_required
@require_POST
def admin_recategorise(request: HttpRequest) -> HttpResponse:
    """Re-apply the current rule table to every package, from the screen.

    Runs the existing `recategorise` management command rather than
    reimplementing its walk: ingest assigns a domain only when a package is
    first seen, so this is the one thing that makes an edited rule table
    take effect without waiting for a full rescan, and there must be exactly
    one implementation of it. The command's own closing summary line is
    reported back verbatim — this screen states what the command did, it
    does not paraphrase it.

    # NOTE: synchronous, in the request thread, over every package. Two
    # consequences, both accepted rather than missed. It is an O(rules ×
    # packages) regex walk against a ~1400-package catalogue, so the request
    # is slow by construction; and `CategoryRule.clean()` only checks that a
    # pattern *compiles*, not that it terminates, so an admin who enters a
    # catastrophically backtracking pattern (`(a+)+$`) ties up a worker for
    # as long as it runs. Admin-only and self-inflicted — the generated
    # per-package override patterns are safe by construction (`re.escape`
    # plus a literal alternation) — and moving it to Celery would cost the
    # summary line this screen exists to show. Revisit if either the
    # catalogue or the rule table grows an order of magnitude.
    """
    output = io.StringIO()
    call_command('recategorise', stdout=output)
    lines = [line for line in output.getvalue().splitlines() if line.strip()]
    summary = lines[-1] if lines else ''
    if not is_htmx(request):
        return _redirect_to_screen(error='', rules_open=True)
    context = {**_rules_context(), **_mapping_context(), 'recategorise_summary': summary}
    return render(request, _TEMPLATE_RULES_RESPONSE, context)


# --------------------------------------------------------------------------
# responses
# --------------------------------------------------------------------------


def _respond(
    request: HttpRequest, template: str, context: dict[str, object], *, error: str
) -> HttpResponse:
    """Swap the affected card back for htmx; redirect for anything else.

    Every mutating control on this screen is an htmx form, so the common
    path re-renders just the card it changed. A POST that arrives without
    htmx (a browser with scripting off, `curl`, a test) still works: it ends
    in a redirect back to the screen, carrying any validation error in the
    query string so the message survives the redirect without needing a
    session round trip.
    """
    if is_htmx(request):
        return render(request, template, context)
    return _redirect_to_screen(error=error, rules_open=False)


def _redirect_to_screen(*, error: str, rules_open: bool) -> HttpResponse:
    params = {key: value for key, value in ((ERROR_PARAM, error),) if value}
    if rules_open:
        params[RULES_PARAM] = '1'
    target = reverse(ADMIN_SCAN_ROUTE)
    return redirect(f'{target}?{urlencode(params)}' if params else target)


# --------------------------------------------------------------------------
# roots
# --------------------------------------------------------------------------


def _validate_kind(kind: str) -> str:
    if kind not in {SoftwareKind.MODULE, SoftwareKind.CONTAINER}:
        return f'{kind or "(none)"} is not a scan root kind.'
    return ''


def _normalise_path(raw_path: str) -> str:
    """The path as the collector will send it, or `''` for blank input.

    The collector uploads `str(pathlib.Path(--root))`, and ingest authorises
    by string equality — so the stored path must be the *normalised* form or
    the two can disagree by a trailing slash. `/data/modules/` registered
    here against `--root /data/modules/` on the node would 403 every upload,
    with a message that deliberately refuses to name the mismatch (it must
    not confirm which roots exist to an out-of-scope token), beside a row
    that looks correct. `PurePosixPath` applies exactly `Path`'s rules:
    trailing and doubled separators and `.` components collapse, and nothing
    touches the filesystem.
    """
    path = raw_path.strip()
    if not path:
        return ''
    return str(PurePosixPath(path))


def _validate_path(raw_path: str, *, exclude_id: int | None = None) -> str:
    """Reject anything the collector could not be pointed at, in words.

    Absolute-only is not pedantry: the collector resolves a root against its
    own working directory on a cluster node, so a relative path here would
    silently mean a different directory there — or nothing at all.
    """
    path = _normalise_path(raw_path)
    if not path:
        return 'A scan root needs a path.'
    if not path.startswith('/'):
        return f'{path} is not an absolute path — a scan root must start with "/".'
    if len(path) > _MAX_PATH_LENGTH:
        return 'That path is too long to store.'
    duplicates = ScanRoot.objects.filter(path=path)
    if exclude_id is not None:
        duplicates = duplicates.exclude(pk=exclude_id)
    if duplicates.exists():
        return f'{path} is already configured as a scan root.'
    return ''


def _all_roots() -> list[ScanRoot]:
    """Every root, in one query. Both tables and the watcher derive from this."""
    return list(ScanRoot.objects.all())


def _root_row(root: ScanRoot) -> RootRow:
    return RootRow(
        id=root.pk,
        path=root.path,
        count_label=_count_label(root),
        status_label=root.status,
        status_token=_STATUS_TOKEN[root.status],
        enabled=root.enabled,
    )


def _count_label(root: ScanRoot) -> str:
    """ "412 modulefiles" / "96 .sif", or an em dash for a root never scanned.

    `item_count` defaults to 0 and is only ever written by a completed
    snapshot, so "0 modulefiles" on a root nobody has scanned yet would
    assert an empty directory that has never been looked at.
    """
    if root.last_scanned is None:
        return '—'
    unit = 'modulefiles' if root.kind == SoftwareKind.MODULE else '.sif'
    return f'{root.item_count:,} {unit}'


def _roots_context(*, error: str = '', roots: list[ScanRoot] | None = None) -> dict[str, object]:
    all_roots = _all_roots() if roots is None else roots
    return {
        'module_roots': tuple(
            _root_row(root) for root in all_roots if root.kind == SoftwareKind.MODULE
        ),
        'container_roots': tuple(
            _root_row(root) for root in all_roots if root.kind == SoftwareKind.CONTAINER
        ),
        'root_error': error,
    }


# --------------------------------------------------------------------------
# watcher
# --------------------------------------------------------------------------


def _watcher_context(*, roots: list[ScanRoot] | None = None) -> dict[str, object]:
    """The status line and the log, from one root list and one event query.

    The newest event is read off the head of the log rather than fetched
    again: the log is already ordered newest-first, so `events[0]` *is* the
    last event, and asking the database a second time could only produce a
    different answer than the one on screen.
    """
    all_roots = _all_roots() if roots is None else roots
    log_query = ChangeEvent.objects.select_related('scan_root').order_by('-timestamp')
    events = list(log_query[:LOG_LIMIT])
    state, token = _watcher_state(all_roots)
    return {
        'watcher': Watcher(
            state=state,
            token=token,
            detail=_watcher_detail(all_roots, events[0].timestamp if events else None),
            log=tuple(_log_line(event) for event in events),
        )
    }


def _watcher_state(roots: list[ScanRoot]) -> tuple[str, str]:
    """A word for the watcher, derived only from snapshots that actually landed.

    Never the design's flat "running": this server cannot see the
    collector's process — see the module docstring. What it can see is when
    a snapshot last arrived, which is the fact an admin actually needs.
    """
    if not roots:
        return 'no roots configured', 'dim'
    scans = [root.last_scanned for root in roots if root.last_scanned is not None]
    if not scans:
        return 'awaiting first scan', 'warn'
    if timezone.now() - max(scans) <= WATCHER_FRESH_WINDOW:
        return 'receiving scans', 'accent'
    return 'no recent scans', 'warn'


def _watcher_detail(roots: list[ScanRoot], last_event: dt.datetime | None) -> str:
    """The dim line beside the status word."""
    # NOTE: two of the design's three facts here are not recoverable from
    # anything this system stores, and are replaced rather than invented.
    # "4 scan jobs today" would need a record per scan job; `ScanRoot` keeps
    # only `last_scanned`, so the honest count is how many roots were
    # scanned today, and it is labelled as that. "0 failed" would need a
    # record of failed scans; nothing writes one — a collector that dies
    # mid-scan simply never uploads — so the count of roots currently
    # unreadable takes its place, which is a real failure this system does
    # observe.
    today = timezone.localdate()
    scanned_today = sum(
        1
        for root in roots
        if root.last_scanned is not None and timezone.localtime(root.last_scanned).date() == today
    )
    unreadable = sum(1 for root in roots if root.status == ScanRootStatus.UNREADABLE)
    return ' · '.join(
        (
            _last_event_phrase(last_event),
            f'{scanned_today} root{"" if scanned_today == 1 else "s"} scanned today',
            _unreadable_phrase(unreadable),
        )
    )


def _unreadable_phrase(unreadable: int) -> str:
    if unreadable == 0:
        return 'no unreadable roots'
    return f'{unreadable} root{"" if unreadable == 1 else "s"} unreadable'


def _last_event_phrase(last_event: dt.datetime | None) -> str:
    if last_event is None:
        return 'no change events yet'
    return f'last event {timesince(last_event)} ago'


def _log_line(event: ChangeEvent) -> LogLine:
    """One log row: a real `ChangeEvent`, said plainly. See the module docstring."""
    return LogLine(
        stamp=_stamp(event.timestamp),
        message=f'{event.kind} {event.target_description} ({event.scan_root.path})',
        tone=_LOG_TONE[event.kind],
    )


def _stamp(moment: dt.datetime) -> str:
    """`12:04:11` for today, `24 Jul 12:04` for anything older.

    The design's bare clock time is only unambiguous for a log of the last
    few minutes. This log is however much history the catalogue has, which
    on a quiet week is days — a bare time would silently read as "just now".
    """
    local = timezone.localtime(moment)
    if local.date() == timezone.localdate():
        return local.strftime('%H:%M:%S')
    return local.strftime('%d %b %H:%M')


# --------------------------------------------------------------------------
# sidebar — index
# --------------------------------------------------------------------------


def index_size_bytes() -> int | None:
    """On-disk size of the catalogue's own tables, or `None` if unmeasurable.

    `pg_total_relation_size` is the real number — heap, indexes and TOAST
    for each of the software app's tables — not an estimate derived from row
    counts. On any backend that is not Postgres there is no equivalent, and
    this returns `None` so the card can mark the figure unmeasured instead
    of printing something made up.
    """
    if connection.vendor != 'postgresql':
        return None
    tables = [
        model._meta.db_table
        for model in (Package, Version, Binary, ManPage, ChangeEvent, ScanRoot, Domain)
    ]
    with connection.cursor() as cursor:
        cursor.execute(
            'SELECT COALESCE(SUM(pg_total_relation_size(pg_class.oid)), 0) '
            'FROM pg_class JOIN pg_namespace ON pg_namespace.oid = pg_class.relnamespace '
            'WHERE pg_class.relname = ANY(%s) AND pg_namespace.nspname = current_schema()',
            [tables],
        )
        row = cursor.fetchone()
    return int(row[0]) if row else None


def _index_context() -> dict[str, object]:
    size = index_size_bytes()
    # The same cached counts the header formats, never a live copy: within
    # the TTL the card and the header must tell one story about the index —
    # stale together beats one of them fresh, on the screen an admin reads
    # to confirm an apply worked.
    counts = index_counts()
    stats = (
        IndexStat('packages', f'{counts.packages:,}', measured=True),
        IndexStat('versions', f'{counts.versions:,}', measured=True),
        IndexStat('binaries', f'{counts.binaries:,}', measured=True),
        IndexStat('man pages', f'{counts.man_pages:,}', measured=True),
        IndexStat(
            'index size',
            str(filesizeformat(size)) if size is not None else UNMEASURED,
            measured=size is not None,
        ),
        # NOTE: no scan is timed anywhere — the snapshot contract carries
        # `scanned_at` and no duration, and `ScanRoot` records only when a
        # scan last finished — so a full-rescan estimate would be a number
        # with nothing behind it on the one screen whose purpose is proof.
        # Marked unmeasured until the collector reports how long a root took;
        # the estimate is then the sum of the per-root durations.
        IndexStat('full rescan', UNMEASURED, measured=False),
    )
    return {'index_stats': stats}


# --------------------------------------------------------------------------
# sidebar — request queue
# --------------------------------------------------------------------------


def _queue_context() -> dict[str, object]:
    requests = SoftwareRequest.objects.select_related('user').order_by('-created_at')[:QUEUE_LIMIT]
    new_count = SoftwareRequest.objects.filter(status=RequestStatus.NEW).count()
    return {
        'queue': tuple(_queue_row(item) for item in requests),
        'queue_new_label': f'{new_count} new',
        'request_statuses': RequestStatus.choices,
    }


def _queue_row(item: SoftwareRequest) -> QueueRow:
    return QueueRow(
        id=item.pk,
        status=item.status,
        badge_token=_REQUEST_BADGE_TOKEN[item.status],
        name=item.name,
        version=item.version,
        requester=item.user.get_username(),
        admin_note=item.admin_note,
        support_notified=item.support_notified_at is not None,
    )


# --------------------------------------------------------------------------
# sidebar — category mapping
# --------------------------------------------------------------------------


def _mapping_context() -> dict[str, object]:
    uncategorised = Package.objects.filter(domain__slug=UNCATEGORISED_DOMAIN_SLUG).count()
    noun = 'package is' if uncategorised == 1 else 'packages are'
    return {'uncategorised_label': f'{uncategorised:,} {noun} uncategorised.'}


def _rules_context(
    *, error: str = '', domain_error: str = '', domain_summary: str = ''
) -> dict[str, object]:
    rules = CategoryRule.objects.select_related('domain').order_by('priority', 'pattern')
    return {
        'rules': tuple(
            RuleRow(
                id=rule.pk,
                pattern=rule.pattern,
                rule_type=rule.rule_type,
                domain_name=rule.domain.name,
                priority=rule.priority,
            )
            for rule in rules
        ),
        'rule_types': CategoryRuleType.choices,
        'rule_domains': tuple(Domain.objects.all()),
        'rule_error': error,
        'recategorise_summary': '',
        **_domains_context(error=domain_error, summary=domain_summary),
    }


def _domains_context(*, error: str = '', summary: str = '') -> dict[str, object]:
    """The Domains table. One annotated query, whatever the row count.

    `order_by` is explicit and load-bearing: adding an aggregate makes this a
    GROUP BY query, and Django ignores `Meta.ordering` on those — the SQL comes
    back with no ORDER BY at all, so the table renders in whatever order
    Postgres happens to return. `Domain.Meta.ordering` is repeated here rather
    than relied upon, and `display_order` is the column the admin edits, so a
    table that ignored it would make that control look broken.
    """
    domains = Domain.objects.annotate(package_count=Count('packages')).order_by(
        'display_order', 'name'
    )
    return {
        'domains': tuple(
            DomainRow(
                id=domain.pk,
                slug=domain.slug,
                name=domain.name,
                display_order=domain.display_order,
                package_count=domain.package_count,
                deletable=domain.slug != UNCATEGORISED_DOMAIN_SLUG,
            )
            for domain in domains
        ),
        'domain_error': error,
        'domain_summary': summary,
    }


def _create_rule(request: HttpRequest) -> str:
    """Validate and save one new rule, returning an error message or ''."""
    domain = Domain.objects.filter(pk=_as_int(request.POST.get('domain', ''))).first()
    if domain is None:
        return 'Choose a domain for the rule.'
    pattern = request.POST.get('pattern', '').strip()
    if not pattern:
        return 'A rule needs a pattern.'
    rule_type = request.POST.get('rule_type', '')
    if rule_type not in CategoryRuleType.values:
        return f'{rule_type or "(none)"} is not a rule type.'

    rule = CategoryRule(
        pattern=pattern,
        rule_type=rule_type,
        domain=domain,
        priority=_as_int(request.POST.get('priority', '')) or 100,
    )
    try:
        rule.full_clean()
    except ValidationError as invalid:
        return '; '.join(
            message for messages in invalid.message_dict.values() for message in messages
        )
    rule.save()
    return ''


def _as_int(raw: str) -> int:
    try:
        return int(raw)
    except (TypeError, ValueError):
        return 0


# --------------------------------------------------------------------------
# header
# --------------------------------------------------------------------------


def _header_context(request: HttpRequest) -> dict[str, object]:
    """Context for the shared `partials/app_header.html`.

    Same shell as the catalog and request screens; `request software` is
    left out because this screen's audience is staff configuring the
    scanner, and `software` links back to the catalogue itself.
    """
    display_name = header_display_name(request)
    return {
        'header_stats': _index_stats(),
        'header_nav_links': [
            {'label': 'catalogue', 'url': reverse('software_list')},
            {'label': 'docs', 'url': docs_url()},
        ],
        'header_user': {
            'initials': _initials(display_name),
            'username': display_name,
        },
        **signed_in_header_context(request),
    }
