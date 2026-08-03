"""Tests for the authentication flow: backend, admin gate, and a full round trip.

Three layers, each exercising a different part of the boundary:

- `TestBackend` calls `IlifuOIDCAuthenticationBackend`'s methods directly
  with fabricated claims dicts — fast, and isolates the backend's own
  behaviour (subject-keyed matching, admin-group sync) from the OIDC
  protocol dance around it.
- `TestUserIsSoftwareAdmin` / `TestAdminRequiredDecorator` /
  `TestAdminRequiredMixin` exercise the gate from `accounts.permissions`
  against anonymous, authenticated-non-admin and authenticated-admin
  requests.
- `test_should_run_a_full_devauth_login_and_sync_the_admin_group` is the one
  genuine end-to-end test: it drives the real
  `OIDCAuthenticationRequestView` → devauth's `/authorize` picker →
  `OIDCAuthenticationCallbackView` → devauth's `/token` and `/userinfo`,
  with `requests` transparently redirected into Django's own test client
  (see `_route_requests_through_test_client`) instead of a real network
  call. It is the test that actually proves devauth and
  `IlifuOIDCAuthenticationBackend` interoperate — the rest of this file
  tests each side of that boundary in isolation.
"""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser, Group
from django.core.exceptions import PermissionDenied, SuspiciousOperation
from django.db import IntegrityError
from django.test import Client, RequestFactory, override_settings
from django.urls import reverse
from django.views import View

from ilifu_catalog.accounts.backends import IlifuOIDCAuthenticationBackend
from ilifu_catalog.accounts.claims import resolve_identity, username_candidates
from ilifu_catalog.accounts.models import OIDCIdentity, UserProfile
from ilifu_catalog.accounts.permissions import (
    ADMIN_GROUP_NAME,
    AdminRequiredMixin,
    admin_required,
    user_is_software_admin,
)
from ilifu_catalog.devauth.fixtures import ADMIN_USER

pytestmark = pytest.mark.django_db

ROUND_TRIP_URLCONF = 'tests.oidc_round_trip_urlconf'


@admin_required
def _dummy_admin_view(request: Any) -> Any:
    from django.http import HttpResponse

    return HttpResponse('ok')


class _DummyAdminView(AdminRequiredMixin, View):
    def get(self, request: Any) -> Any:
        from django.http import HttpResponse

        return HttpResponse('ok')


def _admin_user() -> Any:
    user = get_user_model().objects.create_user(username='an-admin')
    admin_group, _ = Group.objects.get_or_create(name=ADMIN_GROUP_NAME)
    user.groups.add(admin_group)
    return user


def _plain_user() -> Any:
    return get_user_model().objects.create_user(username='a-plain-user')


#: Claims shaped like the ilifu realm's, for a fictional user.
def _claims(**overrides: Any) -> dict[str, Any]:
    base = {
        'sub': 'sub-riya',
        'email_verified': True,
        'name': 'Riya Patel',
        'preferred_username': 'riya',
        'given_name': 'Riya',
        'family_name': 'Patel',
        'email': 'riya@example.ac.za',
    }
    merged = {**base, **overrides}
    return {key: value for key, value in merged.items() if value is not None}


ADMIN_ALLOW_LIST = ['riya@example.ac.za']


class TestBackendIdentity:
    """Who a login resolves to, and what is stored about them."""

    @staticmethod
    def _backend() -> IlifuOIDCAuthenticationBackend:
        return IlifuOIDCAuthenticationBackend()

    def test_should_reject_claims_missing_a_subject(self) -> None:
        assert self._backend().verify_claims({'email': 'no-subject@example.ac.za'}) is False

    def test_should_accept_claims_that_have_a_subject(self) -> None:
        assert self._backend().verify_claims({'sub': 'user-1'}) is True

    def test_should_accept_claims_with_a_subject_but_no_email(self) -> None:
        """A user without an email must still be able to sign in, as a non-admin.

        mozilla's own `verify_claims` refuses this whenever `email` is in
        `OIDC_RP_SCOPES`, which it is — so this asserts the override is still
        in place, not merely that the code happens to work.
        """
        assert self._backend().verify_claims({'sub': 'user-1'}) is True

    def test_should_name_the_username_from_preferred_username(self) -> None:
        user = self._backend().create_user(_claims())

        assert user.username == 'riya'

    def test_should_split_the_name_across_first_and_last_name(self) -> None:
        user = self._backend().create_user(_claims())

        assert (user.first_name, user.last_name) == ('Riya', 'Patel')
        assert user.get_full_name() == 'Riya Patel'

    def test_should_store_the_subject_in_its_own_identity_row(self) -> None:
        user = self._backend().create_user(_claims())

        assert OIDCIdentity.objects.get(user=user).subject == 'sub-riya'

    def test_should_give_the_new_user_a_theme_profile(self) -> None:
        """The `post_save` receiver runs inside `create_user`'s transaction."""
        user = self._backend().create_user(_claims())

        # '' is "no explicit choice": the row tracks DEFAULT_THEME until the
        # user picks something from the theme menu.
        assert user.profile.theme == ''

    def test_should_store_no_email_address(self) -> None:
        """The whole point. Asserted on the model, not on the mapper."""
        user = self._backend().create_user(_claims())

        assert user.email == ''

    def test_should_leave_no_stored_email_anywhere_after_a_login(self) -> None:
        backend = self._backend()
        backend.create_user(_claims())
        backend.create_user(_claims(sub='sub-asha', preferred_username='asha'))

        assert get_user_model().objects.exclude(email='').count() == 0

    def test_should_fall_back_to_the_subject_when_no_username_claim_arrives(self) -> None:
        user = self._backend().create_user(_claims(preferred_username=None))

        assert user.username == 'sub-riya'

    def test_should_find_an_existing_user_by_subject_not_by_username(self) -> None:
        """An address or a username being reassigned must not hand over an account."""
        backend = self._backend()
        backend.create_user(_claims())
        second = backend.create_user(_claims(sub='sub-other', preferred_username='other'))

        found = backend.filter_users_by_claims(_claims(sub='sub-other', preferred_username='riya'))

        assert list(found) == [second]

    def test_should_not_match_a_user_who_has_no_identity_row(self) -> None:
        """A break-glass `createsuperuser` account is unreachable by any claim."""
        get_user_model().objects.create_user(username='local-admin', password='x')

        found = self._backend().filter_users_by_claims(_claims(preferred_username='local-admin'))

        assert list(found) == []

    def test_should_refresh_the_stored_name_and_username_on_a_later_login(self) -> None:
        backend = self._backend()
        user = backend.create_user(_claims())

        backend.update_user(
            user,
            _claims(preferred_username='riya.patel', given_name='Riya', family_name='Naidoo'),
        )

        user.refresh_from_db()
        assert user.username == 'riya.patel'
        assert user.last_name == 'Naidoo'

    def test_should_keep_the_stored_username_when_the_claim_stops_arriving(self) -> None:
        """A dropped mapper must not rewrite an established name to the UUID.

        Removing the `preferred_username` mapper from the client — or no
        longer granting `profile` — does not error; the token just carries
        fewer claims. Without this guard the next login would silently
        restore the subject-UUID usernames this branch exists to remove.
        """
        backend = self._backend()
        user = backend.create_user(_claims())

        backend.update_user(user, _claims(preferred_username=None))

        user.refresh_from_db()
        assert user.username == 'riya'

    def test_should_keep_the_stored_names_when_the_name_claims_stop_arriving(self) -> None:
        backend = self._backend()
        user = backend.create_user(_claims())

        backend.update_user(user, _claims(name=None, given_name=None, family_name=None))

        user.refresh_from_db()
        assert (user.first_name, user.last_name) == ('Riya', 'Patel')

    def test_should_adopt_the_claimed_username_when_the_claim_starts_arriving(self) -> None:
        """The inverse direction still updates: a UUID-named account heals."""
        backend = self._backend()
        user = backend.create_user(_claims(preferred_username=None))
        assert user.username == 'sub-riya'

        backend.update_user(user, _claims())

        user.refresh_from_db()
        assert user.username == 'riya'

    def test_should_keep_the_same_account_across_a_rename(self) -> None:
        """A rename must not orphan anything the user owns."""
        backend = self._backend()
        user = backend.create_user(_claims())
        original_pk = user.pk

        backend.update_user(user, _claims(preferred_username='renamed'))

        assert user.pk == original_pk
        assert OIDCIdentity.objects.get(subject='sub-riya').user_id == original_pk

    def test_should_describe_a_login_by_subject_and_never_by_email(self) -> None:
        described = self._backend().describe_user_by_claims(_claims())

        assert 'sub-riya' in described
        assert '@' not in described

    def test_should_describe_an_identity_row_by_user_and_subject(self) -> None:
        user = self._backend().create_user(_claims())

        assert str(user.oidc_identity) == f'{user.pk} → sub-riya'


class TestBackendUsernameCollisions:
    """Two people cannot hold one username, and the incumbent always wins."""

    @staticmethod
    def _backend() -> IlifuOIDCAuthenticationBackend:
        return IlifuOIDCAuthenticationBackend()

    def test_should_disambiguate_when_the_username_is_held_by_another_subject(self) -> None:
        backend = self._backend()
        incumbent = backend.create_user(_claims(sub='sub-first'))

        newcomer = backend.create_user(_claims(sub='sub-second'))

        assert newcomer.username.startswith('riya-')
        incumbent.refresh_from_db()
        assert incumbent.username == 'riya'

    def test_should_not_resolve_onto_or_rename_a_break_glass_local_account(self) -> None:
        """The account whose compromise no env-var edit can revoke.

        A `createsuperuser` user named `riya` must neither be handed to a
        Keycloak user of the same name, nor renamed out of the way for them.
        """
        local = get_user_model().objects.create_user(username='riya', password='x')

        newcomer = self._backend().create_user(_claims())

        assert newcomer.pk != local.pk
        local.refresh_from_db()
        assert local.username == 'riya'

    def test_should_keep_its_own_username_on_a_re_login(self) -> None:
        """Excluding self is what stops a user colliding with themselves."""
        backend = self._backend()
        user = backend.create_user(_claims())

        backend.update_user(user, _claims())

        user.refresh_from_db()
        assert user.username == 'riya'

    def test_should_rename_in_place_for_a_case_only_change(self) -> None:
        backend = self._backend()
        user = backend.create_user(_claims())

        backend.update_user(user, _claims(preferred_username='Riya'))

        user.refresh_from_db()
        assert user.username == 'Riya'
        assert get_user_model().objects.count() == 1

    def test_should_treat_a_case_variant_of_another_user_as_a_collision(self) -> None:
        """Django's unique constraint is case-sensitive; the header is not."""
        backend = self._backend()
        backend.create_user(_claims(sub='sub-first', preferred_username='Riya'))

        newcomer = backend.create_user(_claims(sub='sub-second', preferred_username='riya'))

        assert newcomer.username != 'riya'

    def test_should_offer_the_same_disambiguated_name_on_a_retry(self) -> None:
        """Deterministic, so a half-failed first login converges on retry."""
        backend = self._backend()
        backend.create_user(_claims(sub='sub-first'))
        first_attempt = backend.create_user(_claims(sub='sub-second')).username
        get_user_model().objects.filter(username=first_attempt).delete()

        second_attempt = backend.create_user(_claims(sub='sub-second')).username

        assert second_attempt == first_attempt

    def test_should_fail_the_login_cleanly_when_every_candidate_is_taken(self) -> None:
        backend = self._backend()
        identity = resolve_identity(_claims(), admin_emails=[])
        for taken in username_candidates(identity):
            get_user_model().objects.create_user(username=taken)

        with pytest.raises(SuspiciousOperation):
            backend.create_user(_claims())

    def test_should_warn_with_both_subjects_and_no_address_on_a_collision(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        backend = self._backend()
        backend.create_user(_claims(sub='sub-first'))

        with caplog.at_level(logging.WARNING):
            backend.create_user(_claims(sub='sub-second'))

        assert 'sub-first' in caplog.text
        assert 'sub-second' in caplog.text
        assert '@' not in caplog.text

    def test_should_not_warn_again_on_a_later_login_of_a_disambiguated_account(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """One collision, one warning — not one per login for ever.

        The disambiguated user's every subsequent login still resolves to a
        name that differs from the one their claims ask for. That is the
        already-reported state persisting, not a new event; re-warning on
        each of them buries the log line that means something under copies
        that mean nothing, plus an extra query per login.
        """
        backend = self._backend()
        backend.create_user(_claims(sub='sub-first'))
        disambiguated = backend.create_user(_claims(sub='sub-second'))
        caplog.clear()  # drop the (correct) warning the create itself logged

        with caplog.at_level(logging.WARNING):
            backend.update_user(disambiguated, _claims(sub='sub-second'))

        assert caplog.records == []


class TestBackendAdminAllowList:
    """Admin comes from configuration, and is re-derived on every login."""

    @staticmethod
    def _backend() -> IlifuOIDCAuthenticationBackend:
        return IlifuOIDCAuthenticationBackend()

    @override_settings(ILIFU_ADMIN_EMAILS=ADMIN_ALLOW_LIST)
    def test_should_grant_admin_when_the_verified_address_is_allow_listed(self) -> None:
        user = self._backend().create_user(_claims())

        assert user.groups.filter(name=ADMIN_GROUP_NAME).exists()

    @override_settings(ILIFU_ADMIN_EMAILS=['RIYA@EXAMPLE.AC.ZA'])
    def test_should_grant_admin_across_a_case_difference(self) -> None:
        user = self._backend().create_user(_claims())

        assert user.groups.filter(name=ADMIN_GROUP_NAME).exists()

    @override_settings(ILIFU_ADMIN_EMAILS=['someone.else@example.ac.za'])
    def test_should_deny_admin_when_the_address_is_not_allow_listed(self) -> None:
        user = self._backend().create_user(_claims())

        assert not user.groups.filter(name=ADMIN_GROUP_NAME).exists()

    @override_settings(ILIFU_ADMIN_EMAILS=ADMIN_ALLOW_LIST)
    def test_should_deny_admin_when_the_address_is_unverified(self) -> None:
        """The self-promotion guard, end to end through the backend."""
        user = self._backend().create_user(_claims(email_verified=None))

        assert not user.groups.filter(name=ADMIN_GROUP_NAME).exists()

    @override_settings(ILIFU_ADMIN_EMAILS=ADMIN_ALLOW_LIST)
    def test_should_deny_admin_when_the_claims_carry_no_address(self) -> None:
        user = self._backend().create_user(_claims(email=None))

        assert not user.groups.filter(name=ADMIN_GROUP_NAME).exists()

    def test_should_revoke_admin_on_a_later_login_after_removal_from_the_list(self) -> None:
        """Privilege must not only ever accrete."""
        backend = self._backend()
        with override_settings(ILIFU_ADMIN_EMAILS=ADMIN_ALLOW_LIST):
            user = backend.create_user(_claims())
            assert user.groups.filter(name=ADMIN_GROUP_NAME).exists()

        with override_settings(ILIFU_ADMIN_EMAILS=['someone.else@example.ac.za']):
            backend.update_user(user, _claims())

        user.refresh_from_db()
        assert not user.groups.filter(name=ADMIN_GROUP_NAME).exists()

    def test_should_grant_admin_on_a_later_login_after_addition_to_the_list(self) -> None:
        backend = self._backend()
        with override_settings(ILIFU_ADMIN_EMAILS=['someone.else@example.ac.za']):
            user = backend.create_user(_claims())
            assert not user.groups.filter(name=ADMIN_GROUP_NAME).exists()

        with override_settings(ILIFU_ADMIN_EMAILS=ADMIN_ALLOW_LIST):
            backend.update_user(user, _claims())

        user.refresh_from_db()
        assert user.groups.filter(name=ADMIN_GROUP_NAME).exists()


class TestBackendAtomicity:
    """A half-written account is worse than a refused login.

    Both write paths take the same shape: everything inside one transaction,
    `IntegrityError` caught outside it and turned into the `SuspiciousOperation`
    that `mozilla_django_oidc` treats as an ordinary failed login. See
    `create_user` for why the catch cannot sit inside the block.
    """

    def test_should_create_nothing_when_the_identity_row_cannot_be_written(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def explode(*args: Any, **kwargs: Any) -> None:
            raise IntegrityError('simulated failure writing the identity row')

        monkeypatch.setattr(OIDCIdentity.objects, 'create', explode)

        with pytest.raises(SuspiciousOperation):
            IlifuOIDCAuthenticationBackend().create_user(_claims())

        assert get_user_model().objects.filter(username='riya').count() == 0
        assert UserProfile.objects.count() == 0

    def test_should_fail_the_login_cleanly_when_a_rename_loses_a_race(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The update path's mirror of `create_user`'s guard.

        `_available_username` checks and then saves, so a username freed by a
        third person's rename can be found free by two logins at once. The
        loser hits the unique constraint, and must fail its login the way a
        collision on create does rather than escaping as a 500. Patching the
        chosen name to one already held is what that lost race looks like from
        `save()`'s side.
        """
        backend = IlifuOIDCAuthenticationBackend()
        user = backend.create_user(_claims())
        get_user_model().objects.create_user(username='taken-by-the-winner')
        monkeypatch.setattr(
            IlifuOIDCAuthenticationBackend,
            '_available_username',
            classmethod(
                lambda cls, identity, *, exclude_pk, current_username=None: 'taken-by-the-winner'
            ),
        )

        with pytest.raises(SuspiciousOperation):
            backend.update_user(user, _claims())

        user.refresh_from_db()
        assert user.username == 'riya'


class TestUserProfileSignal:
    """`accounts.apps.create_profile_for_new_user` — every user gets a profile for free."""

    def test_should_create_a_default_theme_profile_for_every_new_user(self) -> None:
        user = get_user_model().objects.create_user(username='someone-new')

        assert user.profile.theme == ''

    def test_should_not_create_a_second_profile_on_a_later_save(self) -> None:
        user = get_user_model().objects.create_user(username='someone-else')
        user.first_name = 'Someone Else'
        user.save()

        assert UserProfile.objects.filter(user=user).count() == 1

    def test_should_describe_itself_by_user_and_theme(self) -> None:
        user = get_user_model().objects.create_user(username='str-test-user')

        assert str(user.profile) == f'{user.pk} → (default)'


class TestUserIsSoftwareAdmin:
    def test_should_deny_an_anonymous_user(self) -> None:
        assert user_is_software_admin(AnonymousUser()) is False

    def test_should_deny_an_authenticated_user_without_the_group(self) -> None:
        assert user_is_software_admin(_plain_user()) is False

    def test_should_grant_an_authenticated_user_with_the_group(self) -> None:
        assert user_is_software_admin(_admin_user()) is True


class TestAdminRequiredDecorator:
    def _request(self, user: Any) -> Any:
        request = RequestFactory().get('/admin-only/')
        request.user = user
        return request

    def test_should_redirect_an_anonymous_request_to_login(self) -> None:
        response = _dummy_admin_view(self._request(AnonymousUser()))

        assert response.status_code == 302
        assert reverse('oidc_authentication_init') in response.url

    def test_should_deny_an_authenticated_non_admin_request(self) -> None:
        with pytest.raises(PermissionDenied):
            _dummy_admin_view(self._request(_plain_user()))

    def test_should_allow_an_authenticated_admin_request(self) -> None:
        response = _dummy_admin_view(self._request(_admin_user()))

        assert response.status_code == 200


class TestAdminRequiredMixin:
    def _request(self, user: Any) -> Any:
        request = RequestFactory().get('/admin-only/')
        request.user = user
        return request

    def test_should_redirect_an_anonymous_request_to_login(self) -> None:
        response = _DummyAdminView.as_view()(self._request(AnonymousUser()))

        assert response.status_code == 302
        assert reverse('oidc_authentication_init') in response.url

    def test_should_deny_an_authenticated_non_admin_request(self) -> None:
        with pytest.raises(PermissionDenied):
            _DummyAdminView.as_view()(self._request(_plain_user()))

    def test_should_allow_an_authenticated_admin_request(self) -> None:
        response = _DummyAdminView.as_view()(self._request(_admin_user()))

        assert response.status_code == 200


def _route_requests_through_test_client(monkeypatch: pytest.MonkeyPatch, client: Client) -> None:
    """Redirect every `requests` call onto Django's own test client.

    `mozilla_django_oidc` talks to the token/userinfo/jwks endpoints with
    the `requests` library, expecting a real network round trip. Devauth
    *is* this same test process, so rather than standing up a real HTTP
    server, every `requests.sessions.Session.request` call (the one method
    both `requests.get` and `requests.post` funnel through) is redirected
    into `client` — same routing, same views, no socket involved. Only the
    path and query string of the target URL matter; scheme and host are
    discarded exactly the way Django's test client already treats them.
    """
    import requests
    from requests.models import Response
    from requests.structures import CaseInsensitiveDict

    def fake_request(self: Any, method: str, url: str, **kwargs: Any) -> Response:
        parsed = urlsplit(url)
        path_and_query = parsed.path + (f'?{parsed.query}' if parsed.query else '')
        extra = {
            f'HTTP_{key.upper().replace("-", "_")}': value
            for key, value in (kwargs.get('headers') or {}).items()
        }

        if method.upper() == 'GET':
            django_response = client.get(path_and_query, **extra)
        else:
            django_response = client.post(path_and_query, data=kwargs.get('data'), **extra)

        response = Response()
        response.status_code = django_response.status_code
        response._content = django_response.content
        response.headers = CaseInsensitiveDict(django_response.headers.items())
        response.url = url
        return response

    monkeypatch.setattr(requests.sessions.Session, 'request', fake_request)


def test_should_run_a_full_devauth_login_and_sync_the_admin_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with override_settings(ROOT_URLCONF=ROUND_TRIP_URLCONF, DEBUG=True):
        client = Client()
        _route_requests_through_test_client(monkeypatch, client)

        init_response = client.get(reverse('oidc_authentication_init'))
        assert init_response.status_code == 302
        authorize_url = init_response.url

        picker_response = client.get(authorize_url)
        assert picker_response.status_code == 200
        assert ADMIN_USER.label in picker_response.content.decode()

        query = parse_qs(urlsplit(authorize_url).query)
        authorize_submit = client.post(
            urlsplit(authorize_url).path,
            {
                'user_key': ADMIN_USER.key,
                'redirect_uri': query['redirect_uri'][0],
                'state': query['state'][0],
                'nonce': query.get('nonce', [''])[0],
            },
        )
        assert authorize_submit.status_code == 302

        callback_response = client.get(authorize_submit.url)

    assert callback_response.status_code == 302
    # Follow it rather than pinning the literal. This assertion previously read
    # `== '/'`, which is a 404 — the test proved login redirects somewhere and
    # never that the somewhere exists, so it locked in a broken landing page.
    landing = client.get(callback_response.url)
    assert landing.status_code == 200

    user = get_user_model().objects.get(oidc_identity__subject=ADMIN_USER.key)
    # The 200 above is necessary but not sufficient: `/` serves the public
    # list to anonymous visitors and mozilla's `failure_url` defaults to `/`
    # too, so a failed login lands on the same page with the same status.
    # Only the session proves login_success() ran for this user.
    assert client.session['_auth_user_id'] == str(user.pk)
    assert user.username == ADMIN_USER.username
    assert user.get_full_name() == ADMIN_USER.name
    # The address that decided the group was never written down.
    assert user.email == ''
    assert user_is_software_admin(user) is True


def test_should_not_grant_admin_after_a_full_devauth_login_as_the_plain_user(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ilifu_catalog.devauth.fixtures import PLAIN_USER

    with override_settings(ROOT_URLCONF=ROUND_TRIP_URLCONF, DEBUG=True):
        client = Client()
        _route_requests_through_test_client(monkeypatch, client)

        init_response = client.get(reverse('oidc_authentication_init'))
        authorize_url = init_response.url
        query = parse_qs(urlsplit(authorize_url).query)

        authorize_submit = client.post(
            urlsplit(authorize_url).path,
            {
                'user_key': PLAIN_USER.key,
                'redirect_uri': query['redirect_uri'][0],
                'state': query['state'][0],
                'nonce': query.get('nonce', [''])[0],
            },
        )
        client.get(authorize_submit.url)

    user = get_user_model().objects.get(oidc_identity__subject=PLAIN_USER.key)
    assert client.session['_auth_user_id'] == str(user.pk)
    assert user_is_software_admin(user) is False


def test_should_refuse_admin_after_a_full_devauth_login_with_an_unverified_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The self-promotion attempt, driven through the whole real login flow.

    `UNVERIFIED_ADMIN_USER` carries the *same* allow-listed address as the
    admin fixture under a different subject and without `email_verified` —
    which is exactly the shape a user editing their own email in Keycloak's
    account console would produce. It must reach a working session and no
    admin group.
    """
    from ilifu_catalog.devauth.fixtures import UNVERIFIED_ADMIN_USER

    with override_settings(ROOT_URLCONF=ROUND_TRIP_URLCONF, DEBUG=True):
        client = Client()
        _route_requests_through_test_client(monkeypatch, client)

        init_response = client.get(reverse('oidc_authentication_init'))
        authorize_url = init_response.url
        query = parse_qs(urlsplit(authorize_url).query)

        authorize_submit = client.post(
            urlsplit(authorize_url).path,
            {
                'user_key': UNVERIFIED_ADMIN_USER.key,
                'redirect_uri': query['redirect_uri'][0],
                'state': query['state'][0],
                'nonce': query.get('nonce', [''])[0],
            },
        )
        client.get(authorize_submit.url)

    user = get_user_model().objects.get(oidc_identity__subject=UNVERIFIED_ADMIN_USER.key)
    # "A working session" is half the docstring's promise: without this, the
    # test would pass identically if the login were refused outright.
    assert client.session['_auth_user_id'] == str(user.pk)
    assert user_is_software_admin(user) is False
