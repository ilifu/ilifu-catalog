"""Tests for the software request screen — screen 2 of the handoff design.

Everything here needs a real Postgres: the live catalogue check goes
through `software.search.check_name_exists`, which reads a `pg_trgm`
trigram index (see that module's docstring and the 0002 migration).

Two properties get a test of their own rather than being asserted only in
passing, because the milestone brief calls them out as non-negotiable:

- `test_should_reject_the_request_when_the_licence_checkbox_is_not_ticked`
  and `test_should_never_create_a_row_when_the_licence_checkbox_is_missing_entirely`
  prove the licence gate holds server-side, not just via the disabled
  button.
- `test_should_list_only_the_signed_in_users_own_requests_in_the_sidebar`
  proves request isolation directly against two real, distinct users.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from importlib import import_module
from smtplib import SMTPException
from unittest import mock

import pytest
from django.apps import apps
from django.conf import settings
from django.contrib.auth.models import User
from django.core import mail
from django.db import connection
from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone

from ilifu_catalog.requests_app.models import (
    DeliveryPreference,
    RequestLicence,
    RequestStatus,
    SoftwareRequest,
)
from ilifu_catalog.requests_app.tasks import notify_support_of_request
from ilifu_catalog.software import views_catalog
from ilifu_catalog.software.models import (
    Binary,
    BinaryDiscoveryMethod,
    Domain,
    ManPageDiscoveryMethod,
    Package,
    ScanRoot,
    SoftwareKind,
    Version,
)

pytestmark = pytest.mark.django_db

REQUEST_URL = '/request'
NAME_CHECK_URL = '/request/name-check'


# --------------------------------------------------------------------------
# fixtures and builders
# --------------------------------------------------------------------------


@pytest.fixture
def user() -> User:
    return User.objects.create_user(username='n.mokoena', password='irrelevant')


@pytest.fixture
def other_user() -> User:
    return User.objects.create_user(username='a.smith', password='irrelevant')


@pytest.fixture
def client(user: User) -> Client:
    """A client already signed in — this whole screen is login-gated."""
    signed_in = Client()
    signed_in.force_login(user)
    return signed_in


def _package(name: str, *, domain_slug: str = 'radio-astronomy') -> Package:
    return Package.objects.create(
        slug=name.lower().replace(' ', '-'),
        name=name,
        domain=Domain.objects.get(slug=domain_slug),
        source=SoftwareKind.MODULE,
    )


def _valid_payload(**overrides: str) -> dict[str, str]:
    payload = {
        'name': 'bwa-meth',
        'version': '0.2.7',
        'licence': RequestLicence.MIT,
        'source_url': 'https://github.com/example/bwa-meth',
        'delivery_pref': DeliveryPreference.MODULE,
        'justification': 'Methylation calling for the epigenomics group.',
        'oss_confirmed': 'on',
    }
    payload.update(overrides)
    return payload


# --------------------------------------------------------------------------
# route and access
# --------------------------------------------------------------------------


def test_should_redirect_to_login_when_the_request_form_is_visited_anonymously() -> None:
    response = Client().get(REQUEST_URL)

    assert response.status_code == 302
    assert response.url.startswith(reverse('oidc_authentication_init'))


def test_should_redirect_to_login_when_the_name_check_fragment_is_visited_anonymously() -> None:
    response = Client().get(NAME_CHECK_URL, {'name': 'x'})

    assert response.status_code == 302
    assert response.url.startswith(reverse('oidc_authentication_init'))


def test_should_render_the_form_when_the_request_is_authenticated(client: Client) -> None:
    response = client.get(REQUEST_URL)

    assert response.status_code == 200
    body = response.content.decode()
    assert 'Request software' in body
    assert 'Only free and open-source software can be requested.' in body


def test_should_name_the_route_the_catalog_screen_links_to_when_mounted() -> None:
    """The catalog screen reverses `views_catalog.REQUEST_FORM_ROUTE` for its

    header link and its empty state's `request it →` button. This pins the
    name it reverses against the route this app actually mounts, so a
    rename here fails loudly instead of raising `NoReverseMatch` on a
    screen this app does not own.
    """
    assert reverse(views_catalog.REQUEST_FORM_ROUTE) == REQUEST_URL


# --------------------------------------------------------------------------
# prefill from the catalog's empty state
# --------------------------------------------------------------------------


def test_should_prefill_the_name_field_when_the_query_parameter_is_given(client: Client) -> None:
    body = client.get(REQUEST_URL, {'name': 'bwa-meth'}).content.decode()

    assert 'value="bwa-meth"' in body


def test_should_leave_the_name_field_blank_when_no_query_parameter_is_given(
    client: Client,
) -> None:
    body = client.get(REQUEST_URL).content.decode()

    assert 'id="request-name"' in body
    assert 'value="bwa-meth"' not in body


# --------------------------------------------------------------------------
# the live catalogue check
# --------------------------------------------------------------------------


def test_should_show_the_dim_default_message_when_the_name_field_is_empty(client: Client) -> None:
    body = client.get(REQUEST_URL).content.decode()

    assert 'Checked against the catalogue as you type.' in body
    assert 'request-name-check--dim' in body


def test_should_warn_of_an_existing_package_when_the_candidate_name_matches_one(
    client: Client,
) -> None:
    _package('bwa-meth')

    body = client.get(NAME_CHECK_URL, {'name': 'bwa-meth'}).content.decode()

    assert '⚠ bwa-meth already exists on the cluster' in body
    assert 'request-name-check--warn' in body


def test_should_warn_case_insensitively_when_the_candidate_name_differs_only_in_case(
    client: Client,
) -> None:
    _package('bwa-meth')

    body = client.get(NAME_CHECK_URL, {'name': 'BWA-METH'}).content.decode()

    assert 'already exists on the cluster' in body


def test_should_warn_when_the_candidate_name_matches_a_binary_rather_than_a_package(
    client: Client,
) -> None:
    package = _package('samtools-suite')
    scan_root = ScanRoot.objects.create(path='/software/modules', kind=SoftwareKind.MODULE)
    version = Version.objects.create(
        package=package,
        scan_root=scan_root,
        version='1.0',
        prefix='/software/samtools-suite/1.0',
        modulefile='/modules/samtools-suite/1.0.lua',
        record_type=SoftwareKind.MODULE,
        binaries_discovered_via=BinaryDiscoveryMethod.MODULE_PATH_WALK,
        manpages_discovered_via=ManPageDiscoveryMethod.MODULE_MANPATH_WALK,
        last_scanned=timezone.now(),
    )
    Binary.objects.create(
        version=version, name='bwa-meth-binary', path='/software/bin/bwa-meth-binary'
    )

    body = client.get(NAME_CHECK_URL, {'name': 'bwa-meth-binary'}).content.decode()

    assert 'already exists on the cluster' in body


def test_should_show_the_accent_gap_message_when_the_candidate_name_matches_nothing(
    client: Client,
) -> None:
    body = client.get(NAME_CHECK_URL, {'name': 'genuinely-novel-tool'}).content.decode()

    assert '✓ no match on the cluster — this looks like a genuine gap.' in body
    assert 'request-name-check--accent' in body


def test_should_debounce_the_name_check_by_250ms(client: Client) -> None:
    body = client.get(REQUEST_URL).content.decode()

    assert 'delay:250ms' in body


# --------------------------------------------------------------------------
# the licence gate — server-side
# --------------------------------------------------------------------------


def test_should_reject_the_request_when_the_licence_checkbox_is_not_ticked(
    client: Client,
) -> None:
    payload = _valid_payload()
    del payload['oss_confirmed']

    response = client.post(REQUEST_URL, payload)

    assert response.status_code == 200
    assert not SoftwareRequest.objects.exists()
    assert 'Confirm this software is free and openly licensed' in response.content.decode()


def test_should_never_create_a_row_when_the_licence_checkbox_is_missing_entirely(
    client: Client, user: User
) -> None:
    payload = _valid_payload()
    del payload['oss_confirmed']

    client.post(REQUEST_URL, payload)

    assert not SoftwareRequest.objects.filter(user=user).exists()


def test_should_label_the_delivery_chips_in_lower_case_when_rendered(client: Client) -> None:
    # The hi-fi design writes every control's label in lower case
    # (`no preference` / `lua module` / `container`, matching the catalog
    # screen's `all sources` / `has man` chips). The model's `TextChoices`
    # labels are sentence case because they also read as prose in the
    # notification email; the chips are not prose.
    body = client.get(REQUEST_URL).content.decode()

    assert '<span>no preference</span>' in body
    assert '<span>lua module</span>' in body
    assert '<span>container</span>' in body


def test_should_check_the_default_delivery_radio_when_the_form_renders(client: Client) -> None:
    # The chip highlight is pure CSS over the real radio's `:checked` state,
    # so the initial paint depends on the widget rendering `checked` on the
    # model default ("no preference").
    body = client.get(REQUEST_URL).content.decode()

    assert re.search(r'<input[^>]*value="any"[^>]*checked', body)


def test_should_leave_chip_highlighting_to_css_when_rendering_delivery_chips(
    client: Client,
) -> None:
    # A server-rendered active class would go stale the moment a different
    # chip is clicked: the browser checks the new radio, but the class from
    # render time stays put, and two chips read as selected. The stylesheet's
    # `:has(input:checked)` rule is the single source of the highlight.
    body = client.get(REQUEST_URL).content.decode()

    assert 'request-chip--is-active' not in body


def test_should_disable_the_submit_button_by_default_in_the_markup(client: Client) -> None:
    body = client.get(REQUEST_URL).content.decode()

    assert ':disabled="!ossConfirmed"' in body
    assert 'ossConfirmed: false' in body


# --------------------------------------------------------------------------
# a valid submission
# --------------------------------------------------------------------------


def test_should_create_a_request_owned_by_the_signed_in_user_when_the_form_is_valid(
    client: Client, user: User
) -> None:
    client.post(REQUEST_URL, _valid_payload())

    request = SoftwareRequest.objects.get()
    assert request.user == user
    assert request.name == 'bwa-meth'
    assert request.version == '0.2.7'
    assert request.licence == RequestLicence.MIT
    assert request.delivery_pref == DeliveryPreference.MODULE
    assert request.status == RequestStatus.NEW


def test_should_redirect_back_to_the_request_screen_when_the_form_is_valid(
    client: Client,
) -> None:
    response = client.post(REQUEST_URL, _valid_payload())

    assert response.status_code == 302
    assert response.url == reverse('software_request')


def test_should_email_support_when_a_request_is_submitted(client: Client) -> None:
    client.post(REQUEST_URL, _valid_payload())

    assert len(mail.outbox) == 1
    sent = mail.outbox[0]
    assert 'bwa-meth' in sent.subject
    assert sent.to == [str(settings.SUPPORT_EMAIL)]


def test_should_name_the_requester_by_username_in_the_notification(client: Client) -> None:
    """It used to name them by `str(user)`, which was the OIDC subject UUID."""
    client.post(REQUEST_URL, _valid_payload())

    assert 'n.mokoena' in mail.outbox[0].body


def test_should_tell_support_where_to_find_the_requester(client: Client) -> None:
    """Support cannot reply to the requester: the app stores no address.

    Saying so in the mail is the difference between an unanswered request and
    one somebody knows how to chase.
    """
    client.post(REQUEST_URL, _valid_payload())

    assert 'Keycloak' in mail.outbox[0].body


def test_should_attach_an_html_alternative_when_the_notification_sends(client: Client) -> None:
    """The HTML part is a rendering of the same facts, not extra content."""
    client.post(REQUEST_URL, _valid_payload())

    sent = mail.outbox[0]
    assert len(sent.alternatives) == 1
    html_body, mimetype = sent.alternatives[0]
    assert mimetype == 'text/html'
    for marker in ('bwa-meth', '0.2.7', 'n.mokoena', 'Keycloak'):
        assert marker in html_body


def test_should_escape_markup_in_the_html_part_when_the_justification_contains_html(
    client: Client,
) -> None:
    """The justification is the requester's own text; the HTML part must not
    execute it, and the plain part must not mangle it."""
    client.post(REQUEST_URL, _valid_payload(justification='<b>need & want</b>'))

    sent = mail.outbox[0]
    assert '<b>need & want</b>' in sent.body
    html_body = sent.alternatives[0][0]
    assert '<b>need & want</b>' not in html_body
    assert '&lt;b&gt;need &amp; want&lt;/b&gt;' in html_body


def test_should_linkify_the_source_in_the_html_part_when_it_is_a_web_url(
    client: Client,
) -> None:
    client.post(REQUEST_URL, _valid_payload())

    html_body = mail.outbox[0].alternatives[0][0]
    assert 'href="https://github.com/example/bwa-meth"' in html_body


def test_should_not_linkify_the_source_in_the_html_part_when_it_is_not_a_web_url(
    client: Client,
) -> None:
    """`source_url` is deliberately a plain CharField — the form invites
    `docker://…` and prose like "conda package" — so it is requester-
    controlled text, not a checked URL. Turning an arbitrary scheme into
    an anchor in the one inbox most worth phishing is the only thing the
    HTML part must not do with it."""
    client.post(REQUEST_URL, _valid_payload(source_url='docker://quay.io/biocontainers/bwa-meth'))

    html_body = mail.outbox[0].alternatives[0][0]
    assert 'docker://quay.io/biocontainers/bwa-meth' in html_body
    assert '<a ' not in html_body


def test_should_not_promise_the_requester_an_email(client: Client, user: User) -> None:
    """The app has never been able to email a user, and now never will be.

    A note on a user-facing screen saying otherwise is a promise the system
    cannot keep, so the status card points at itself instead.
    """
    SoftwareRequest.objects.create(
        user=user,
        name='bwa-meth',
        version='0.2.7',
        source_url='https://github.com/example/bwa-meth',
        licence=RequestLicence.MIT,
        delivery_pref=DeliveryPreference.MODULE,
        justification='Needed for a methylation pipeline.',
        status=RequestStatus.BUILDING,
    )

    body = client.get(REQUEST_URL).content.decode()

    assert 'Build in progress' in body
    assert 'emailed' not in body


def test_should_still_show_the_requester_success_when_the_notification_email_fails_to_send(
    client: Client, user: User
) -> None:
    """The row is the record of truth; the notification is best-effort.

    This screen used to 500 on an already-saved row when the relay was down,
    which read as total failure to the one person who could not tell the
    difference. Now the submit succeeds either way and the un-notified state
    surfaces on the admin queue instead.
    """
    with mock.patch(
        'ilifu_catalog.requests_app.tasks.EmailMultiAlternatives',
        side_effect=RuntimeError('smtp is down'),
    ):
        response = client.post(REQUEST_URL, _valid_payload())

    assert response.status_code == 302
    assert SoftwareRequest.objects.filter(user=user, name='bwa-meth').exists()


def test_should_stamp_support_notified_at_when_the_notification_sends(client: Client) -> None:
    client.post(REQUEST_URL, _valid_payload())

    request = SoftwareRequest.objects.get()
    assert request.support_notified_at is not None
    assert len(mail.outbox) == 1


def test_should_leave_support_notified_at_null_when_the_send_fails(
    client: Client, caplog: pytest.LogCaptureFixture
) -> None:
    with mock.patch(
        'ilifu_catalog.requests_app.tasks.EmailMultiAlternatives',
        side_effect=RuntimeError('smtp is down'),
    ):
        response = client.post(REQUEST_URL, _valid_payload())

    assert response.status_code == 302
    assert SoftwareRequest.objects.get().support_notified_at is None
    # Under the suite's eager-propagating celery the task's `Retry` escapes
    # `.delay()` into the view's guarded enqueue, so the ERROR on record is
    # the guard's — the task's own give-up path is exercised by
    # `test_should_give_up_and_log_when_the_relay_never_recovers` below.
    assert any(
        'could not enqueue the support notification' in record.getMessage()
        for record in caplog.records
    )


# The two retry-path tests drive the task with `.apply()` under
# `CELERY_TASK_EAGER_PROPAGATES = False` rather than through the view. With
# propagation on (the suite's default), trace re-raises `Retry` before
# `Task.apply`'s eager re-execution branch can run, so through the view a
# transient failure looks identical to a permanent one. With it off, the
# `Retry` becomes a return value and `apply()` re-runs the signature with
# `retries + 1` — the same requeue-and-re-run loop the real worker performs,
# minus the sixty-second wait. `override_settings` works here because
# celery's `config_from_object('django.conf:settings', ...)` chain reads the
# Django settings object live — writes to `app.conf` itself are shadowed by
# that same chain, which is why this is a Django override and not a conf edit.


@pytest.fixture
def eager_retries() -> Iterator[None]:
    with override_settings(CELERY_TASK_EAGER_PROPAGATES=False):
        yield


def test_should_retry_and_notify_when_the_relay_fails_once_then_recovers(
    user: User, eager_retries: None
) -> None:
    request = SoftwareRequest.objects.create(
        user=user, name='bwa-meth', version='0.2.7', source_url='https://example.org'
    )
    # `mock.DEFAULT` on the second construction: the task goes on to call
    # `.attach_alternative()` and `.send()` on what the constructor returns.
    email = mock.patch(
        'ilifu_catalog.requests_app.tasks.EmailMultiAlternatives',
        side_effect=[SMTPException('greeting refused'), mock.DEFAULT],
    )
    with email as patched:
        notify_support_of_request.apply(args=[request.pk])

    assert patched.call_count == 2
    request.refresh_from_db()
    assert request.support_notified_at is not None


def test_should_give_up_and_log_when_the_relay_never_recovers(
    user: User, eager_retries: None, caplog: pytest.LogCaptureFixture
) -> None:
    """Exhaustion must return, not raise — there is no requester to 500 at."""
    request = SoftwareRequest.objects.create(
        user=user, name='bwa-meth', version='0.2.7', source_url='https://example.org'
    )
    email = mock.patch(
        'ilifu_catalog.requests_app.tasks.EmailMultiAlternatives',
        side_effect=SMTPException('relay is gone'),
    )
    with email as patched:
        notify_support_of_request.apply(args=[request.pk])

    # the first attempt plus max_retries=3
    assert patched.call_count == 4
    request.refresh_from_db()
    assert request.support_notified_at is None
    assert any('never notified' in record.getMessage() for record in caplog.records)


def test_should_not_email_again_when_support_was_already_notified(user: User) -> None:
    """A broker can redeliver a message (worker restart mid-task, a retry the

    first delivery of which did in fact complete), and the task must not turn
    redelivery into a duplicate email in support's inbox or a fresher stamp
    over the real send time. The row itself records whether the news went
    out, so the task checks it before sending — the same running-twice
    posture `software.tasks.apply_pending_snapshot` documents.
    """
    request = SoftwareRequest.objects.create(
        user=user, name='bwa-meth', version='0.2.7', source_url='https://example.org'
    )
    first_send_at = timezone.now()
    SoftwareRequest.objects.filter(pk=request.pk).update(support_notified_at=first_send_at)

    notify_support_of_request(request.pk)

    assert len(mail.outbox) == 0
    request.refresh_from_db()
    assert request.support_notified_at == first_send_at


def test_should_log_and_skip_when_the_request_row_no_longer_exists(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A row can be deleted between enqueue and run; by then there is nobody

    on the other end to hand an error back to, so the task logs and returns
    rather than raising into a retry loop that can never succeed.
    """
    notify_support_of_request(999_999)

    assert len(mail.outbox) == 0
    assert any(record.levelname == 'ERROR' for record in caplog.records)


def test_should_backfill_the_notified_stamp_when_migrating_rows_the_old_code_served(
    user: User,
) -> None:
    """Rows that predate `support_notified_at` were notified *synchronously* —

    the old code emailed before the response went out, or 500ed trying — so
    a NULL stamp on them is an artefact of the column arriving later, not a
    fact about support. Left NULL, every pre-existing row would wear the
    admin queue's "support not notified" marker forever, which is how a
    marker gets trained out of an admin's attention. The backfill stamps
    them with `created_at`: honest about being an approximation, and
    visibly older than any real send.
    """
    backfill_migration = import_module(
        'ilifu_catalog.requests_app.migrations.0003_backfill_support_notified_at'
    )

    legacy = SoftwareRequest.objects.create(
        user=user, name='bwa-meth', version='0.2.7', source_url='https://example.org'
    )
    already_stamped_at = timezone.now()
    stamped = SoftwareRequest.objects.create(
        user=user, name='samtools', version='1.19', source_url='https://example.org'
    )
    SoftwareRequest.objects.filter(pk=stamped.pk).update(support_notified_at=already_stamped_at)

    with connection.schema_editor() as schema_editor:
        backfill_migration.stamp_rows_the_synchronous_code_notified(apps, schema_editor)

    legacy.refresh_from_db()
    stamped.refresh_from_db()
    assert legacy.support_notified_at == legacy.created_at
    assert stamped.support_notified_at == already_stamped_at


def test_should_still_save_the_request_when_the_broker_is_down(client: Client, user: User) -> None:
    """Enqueueing is guarded, unlike the ingest API's `.delay()`: there the

    caller is a retrying collector; here it is a human whose contract is
    "always success". A broker outage surfaces as the admin queue's
    un-notified marker, not a 500.
    """
    with mock.patch(
        'ilifu_catalog.requests_app.views.notify_support_of_request.delay',
        side_effect=RuntimeError('broker is down'),
    ):
        response = client.post(REQUEST_URL, _valid_payload())

    assert response.status_code == 302
    assert SoftwareRequest.objects.filter(user=user, name='bwa-meth').exists()


def test_should_not_create_a_request_when_a_required_field_is_missing(client: Client) -> None:
    payload = _valid_payload()
    payload['version'] = ''

    response = client.post(REQUEST_URL, payload)

    assert response.status_code == 200
    assert not SoftwareRequest.objects.exists()


# --------------------------------------------------------------------------
# request isolation — the sidebar shows only the signed-in user's own rows
# --------------------------------------------------------------------------


def test_should_list_only_the_signed_in_users_own_requests_in_the_sidebar(
    client: Client, user: User, other_user: User
) -> None:
    SoftwareRequest.objects.create(
        user=user,
        name='my-own-tool',
        version='1.0',
        source_url='https://example.com/my-own-tool',
    )
    SoftwareRequest.objects.create(
        user=other_user,
        name='someone-elses-tool',
        version='2.0',
        source_url='https://example.com/someone-elses-tool',
    )

    body = client.get(REQUEST_URL).content.decode()

    assert 'my-own-tool' in body
    assert 'someone-elses-tool' not in body


def test_should_show_no_requests_for_a_user_with_none_yet(client: Client, other_user: User) -> None:
    SoftwareRequest.objects.create(
        user=other_user,
        name='someone-elses-tool',
        version='2.0',
        source_url='https://example.com/someone-elses-tool',
    )

    body = client.get(REQUEST_URL).content.decode()

    assert "haven't requested anything yet" in body


@pytest.mark.parametrize(
    ('status', 'badge_token'),
    [
        (RequestStatus.NEW, 'dim'),
        (RequestStatus.ACCEPTED, 'dim'),
        (RequestStatus.BUILDING, 'warn'),
        (RequestStatus.INSTALLED, 'accent'),
        (RequestStatus.DECLINED, 'err'),
    ],
)
def test_should_badge_each_status_with_its_documented_colour_token(
    client: Client, user: User, status: str, badge_token: str
) -> None:
    SoftwareRequest.objects.create(
        user=user,
        name='badge-check-tool',
        version='1.0',
        source_url='https://example.com/badge-check-tool',
        status=status,
    )

    body = client.get(REQUEST_URL).content.decode()

    assert f'request-badge request-badge--{badge_token}">{status}<' in body


def test_should_show_the_admin_note_when_one_has_been_written(client: Client, user: User) -> None:
    SoftwareRequest.objects.create(
        user=user,
        name='noted-tool',
        version='1.0',
        source_url='https://example.com/noted-tool',
        status=RequestStatus.BUILDING,
        admin_note='Building against CUDA 12; ETA Friday.',
    )

    body = client.get(REQUEST_URL).content.decode()

    assert 'Building against CUDA 12; ETA Friday.' in body


def test_should_fall_back_to_a_default_note_when_admin_note_is_blank(
    client: Client, user: User
) -> None:
    SoftwareRequest.objects.create(
        user=user,
        name='unnoted-tool',
        version='1.0',
        source_url='https://example.com/unnoted-tool',
        status=RequestStatus.INSTALLED,
    )

    body = client.get(REQUEST_URL).content.decode()

    assert 'Installed on the cluster.' in body


# --------------------------------------------------------------------------
# the model itself
# --------------------------------------------------------------------------


def test_should_default_a_new_request_to_new_status_and_no_preference_delivery(
    user: User,
) -> None:
    request = SoftwareRequest.objects.create(
        name='defaults-tool',
        version='1.0',
        source_url='https://example.com/defaults-tool',
        user=user,
    )

    assert request.status == RequestStatus.NEW
    assert request.delivery_pref == DeliveryPreference.NO_PREFERENCE
    assert request.licence == RequestLicence.NOT_SURE
    assert request.catalog_package is None


def test_should_survive_its_catalog_package_being_deleted(user: User) -> None:
    package = _package('linked-tool')
    request = SoftwareRequest.objects.create(
        name='linked-tool',
        version='1.0',
        source_url='https://example.com/linked-tool',
        user=user,
        status=RequestStatus.INSTALLED,
        catalog_package=package,
    )

    package.delete()
    request.refresh_from_db()

    assert request.catalog_package is None


def test_should_render_the_str_with_name_version_and_status(user: User) -> None:
    request = SoftwareRequest.objects.create(
        name='str-tool', version='9.9', source_url='https://example.com/str-tool', user=user
    )

    assert str(request) == 'str-tool 9.9 (new)'
