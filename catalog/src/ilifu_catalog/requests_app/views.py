"""The software request screen — Screen 2 of the handoff design.

Login-gated with the same `accounts.permissions.login_required` the catalog
screen uses: an anonymous visitor is redirected to sign in, never shown the
form, because "every request carries a real identity and research group"
(handoff README).

## The licence gate, twice

The disabled `Submit request` button is the UI half of the licence rule;
this module never trusts it on its own. `forms.SoftwareRequestForm`'s
`oss_confirmed` field is what actually blocks a POST that skipped the
checkbox — see that module's docstring for exactly how a plain
`required=True` `BooleanField` does this with no branch to forget.

## Prefilling from the catalog's empty state

`views_catalog._left_pane` builds its `request it →` link as
`REQUEST_FORM_PATH?name=<query>` (see that module). `NAME_QUERY_PARAM`
below is deliberately the same string (`'name'`) for that reason — this is
the one query parameter this screen honours to prefill the name field, so
the two screens cannot silently drift onto different parameter names.

## The live catalogue check

`_name_check_context` is the one function both `request_form` (the
non-JS-required initial render — so a name prefilled via `?name=` already
shows the right state before any keystroke) and `request_name_check` (the
htmx fragment the name field debounces into) build their context from. Both
delegate to `software.search.check_name_exists` rather than re-implementing
the fuzzy, case-insensitive match against package *and* binary names.

## Request isolation

`_sidebar_requests` filters strictly on `user=request.user` — see
`test_should_isolate_one_users_requests_from_anothers_sidebar` in
`test_request_form.py`, which asserts this against two real, distinct users
rather than trusting the one-line filter by inspection.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final, cast

from django.conf import settings
from django.contrib.auth.models import User
from django.core.mail import send_mail
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.timesince import timesince

from ilifu_catalog.accounts.permissions import login_required
from ilifu_catalog.header import header_display_name, signed_in_header_context
from ilifu_catalog.software import search as search_layer
from ilifu_catalog.software.views_catalog import DOCS_URL, _index_stats, _initials
from ilifu_catalog.theming import theme_for_request

from .forms import SoftwareRequestForm
from .models import RequestStatus, SoftwareRequest

#: Query parameter `views_catalog`'s empty state prefills this screen with.
#: See the module docstring's "Prefilling from the catalog's empty state".
NAME_QUERY_PARAM: Final[str] = 'name'

#: How many of a user's own requests the sidebar shows. The handoff's own
#: sample data shows four; this is generous headroom above that for a heavy
#: requester rather than a tight cap the design ever calls for.
SIDEBAR_HISTORY_LIMIT: Final[int] = 20

#: Badge colour token per status, keyed by the CSS modifier `request.css`
#: defines (`request-badge--<token>`). `building`/`installed`/`declined` are
#: exactly the three the handoff's sample sidebar data shows, mapped to
#: --warn/--accent/--err respectively. `new` and `accepted` are earlier,
#: pre-action stages the handoff never renders a sample badge for; both get
#: `dim` — this screen's existing "nothing to act on yet" treatment — rather
#: than inventing a fourth badge colour the token table doesn't name.
_BADGE_TOKEN_BY_STATUS: Final[dict[str, str]] = {
    RequestStatus.NEW: 'dim',
    RequestStatus.ACCEPTED: 'dim',
    RequestStatus.BUILDING: 'warn',
    RequestStatus.INSTALLED: 'accent',
    RequestStatus.DECLINED: 'err',
}

#: Shown under a request while `admin_note` is still blank. Not in the
#: handoff's sample data (every sample row there already carries a note);
#: these are this screen's own reasonable default per status, overridden
#: the moment an admin writes a real `admin_note`.
#
# NOTE: the BUILDING note used to promise "you'll be emailed when it lands".
# Nothing has ever sent a user an email — the only `send_mail` in this project
# goes to SUPPORT_EMAIL — and now nothing can: the app stores no address (see
# `accounts.claims`). A promise on a user-facing screen that the system cannot
# keep is worse than no promise, so it points at the place the answer really
# does appear, which is this same card.
_DEFAULT_NOTE_BY_STATUS: Final[dict[str, str]] = {
    RequestStatus.NEW: 'Submitted — awaiting review.',
    RequestStatus.ACCEPTED: 'Accepted — build not yet scheduled.',
    RequestStatus.BUILDING: 'Build in progress — this card shows the status as it changes.',
    RequestStatus.INSTALLED: 'Installed on the cluster.',
    RequestStatus.DECLINED: 'Declined — contact support@ilifu.ac.za for details.',
}


@dataclass(frozen=True)
class SidebarRequest:
    """One row of the sidebar's `YOUR REQUESTS` card."""

    status: str
    badge_token: str
    name: str
    version: str
    when: str
    note: str


@login_required
def request_form(request: HttpRequest) -> HttpResponse:
    """The request screen: the form, its licence gate, and the user's own history."""
    if request.method == 'POST':
        form = SoftwareRequestForm(request.POST)
        if form.is_valid():
            _save_and_notify(request, form)
            return redirect(reverse('software_request'))
        name_query = form.data.get('name', '')
    else:
        name_query = request.GET.get(NAME_QUERY_PARAM, '')
        form = SoftwareRequestForm(initial={'name': name_query} if name_query else None)

    return render(request, 'software/request_form.html', _context(request, form, name_query))


@login_required
def request_name_check(request: HttpRequest) -> HttpResponse:
    """The name field's live catalogue-check fragment, debounced by htmx."""
    context = _name_check_context(request.GET.get('name', ''))
    return render(request, 'software/partials/_request_name_check.html', context)


def _save_and_notify(request: HttpRequest, form: SoftwareRequestForm) -> SoftwareRequest:
    """Persist the request, then best-effort email support about it.

    Order matters: the row is saved *first*. A failed send below must never
    lose the request — the row is the record of truth, per the milestone
    brief — so `_notify_support` runs strictly after `save()` rather than
    inside a transaction it could roll back, and any exception it raises
    propagates as a 500 on an already-persisted request rather than
    discarding the ask silently.
    """
    software_request = form.save(commit=False)
    software_request.user = cast(User, request.user)
    software_request.save()
    _notify_support(software_request)
    return software_request


def _notify_support(software_request: SoftwareRequest) -> None:
    """Tell support a request landed, and how to reach the person who made it.

    The requester is named by `get_username()` — Keycloak's
    `preferred_username` — explicitly rather than by interpolating the user
    object and relying on `User.__str__` to be the same thing. It has silently
    been the OIDC subject UUID until now, which is what this email said.

    There is deliberately no reply-to address: this application stores none
    (see `accounts.claims`), so the last line says where to look the username
    up instead of implying support can just hit reply.

    # TODO: synchronous SMTP in the request thread — a slow or unreachable
    # relay holds a worker thread for the full SMTP timeout on every submit.
    # Moving it to a Celery task also moves the failure after the response,
    # which costs the deliberate 500-on-an-already-saved-row contract in
    # `_save_and_notify` — choose a new answer there (e.g. surface failed
    # notifications on the admin queue) as part of the same change.
    """
    username = software_request.user.get_username()
    send_mail(
        subject=f'[ilifu software] request: {software_request.name} {software_request.version}',
        message=(
            f'{username} requested {software_request.name} {software_request.version}.\n\n'
            f'Source: {software_request.source_url}\n'
            f'Licence: {software_request.get_licence_display()}\n'
            f'Delivery preference: {software_request.get_delivery_pref_display()}\n\n'
            f'{software_request.justification}\n\n'
            f'To contact the requester, look up the Keycloak user {username!r} — '
            f'the catalogue stores no email addresses.'
        ),
        from_email=None,
        recipient_list=[_support_email()],
        fail_silently=False,
    )


def _support_email() -> str:
    """`settings.SUPPORT_EMAIL`. See `views_catalog._support_email`'s docstring

    for why the `type: ignore` is narrowed to one accessor rather than
    repeated at every call site — the same reasoning applies here.
    """
    return str(settings.SUPPORT_EMAIL)  # type: ignore[misc]


def _name_check_context(candidate_name: str) -> dict[str, object]:
    """Context for `partials/_request_name_check.html`, built once for both call sites."""
    query = candidate_name.strip()
    matches = search_layer.check_name_exists(query) if query else ()
    return {'query': query, 'match': matches[0] if matches else None}


def _oss_confirmed_initial(form: SoftwareRequestForm) -> bool:
    """Whether the licence checkbox should start ticked when the page renders.

    Always `False` for a fresh GET. For a re-render after a POST that
    failed on some *other* field, reflects whatever was actually posted for
    `oss_confirmed`, so ticking the box and then hitting a version-field
    validation error doesn't silently untick it. This only seeds the
    client-side `ossConfirmed` state the submit button's `:disabled` reads;
    server-side enforcement lives in the form, not here.
    """
    if not form.is_bound:
        return False
    return form.data.get('oss_confirmed') in {'on', 'true', '1'}


def _sidebar_requests(request: HttpRequest) -> tuple[SidebarRequest, ...]:
    """The signed-in user's OWN requests, and only theirs. See the module docstring.

    `request.user` is typed as `AbstractBaseUser | AnonymousUser` generally,
    but this view is `login_required`, so it is always a real `User` by the
    time this runs — see the identical reasoning in
    `accounts.permissions.user_is_software_admin`.
    """
    user = cast(User, request.user)
    queryset = SoftwareRequest.objects.filter(user=user).order_by('-created_at')[
        :SIDEBAR_HISTORY_LIMIT
    ]
    return tuple(_sidebar_row(item) for item in queryset)


def _sidebar_row(item: SoftwareRequest) -> SidebarRequest:
    note = item.admin_note.strip() or _DEFAULT_NOTE_BY_STATUS[item.status]
    return SidebarRequest(
        status=item.status,
        badge_token=_BADGE_TOKEN_BY_STATUS[item.status],
        name=item.name,
        version=item.version,
        when=f'{timesince(item.created_at)} ago',
        note=note,
    )


def _header_context(request: HttpRequest) -> dict[str, object]:
    """Context for the shared `partials/app_header.html`.

    Reuses `views_catalog`'s own `_index_stats`/`_initials` rather than
    recomputing the header stats line or the avatar initials a second way —
    both screens are the same authenticated app shell and must never show a
    different package/binary count or a differently-abbreviated username.
    `request software` is left out of the nav here, unlike the catalog
    screen's header: linking a screen to itself is a no-op a user would
    only ever click by mistake.
    """
    display_name = header_display_name(request)
    return {
        'header_stats': _index_stats(),
        'header_nav_links': [
            {'label': 'docs', 'url': DOCS_URL},
            {'label': 'support', 'url': f'mailto:{_support_email()}'},
        ],
        'header_user': {
            'initials': _initials(display_name),
            'username': display_name,
        },
        **signed_in_header_context(request),
    }


def _context(request: HttpRequest, form: SoftwareRequestForm, name_query: str) -> dict[str, object]:
    return {
        'theme': theme_for_request(request),
        'form': form,
        'support_email': _support_email(),
        'oss_confirmed_initial': _oss_confirmed_initial(form),
        'your_requests': _sidebar_requests(request),
        **_name_check_context(name_query),
        **_header_context(request),
    }
