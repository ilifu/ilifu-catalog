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

from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser, Group
from django.core.exceptions import PermissionDenied
from django.test import Client, RequestFactory, override_settings
from django.urls import reverse
from django.views import View

from ilifu_catalog.accounts.backends import IlifuOIDCAuthenticationBackend
from ilifu_catalog.accounts.claims import ADMIN_GROUP_NAME
from ilifu_catalog.accounts.models import Theme, UserProfile
from ilifu_catalog.accounts.permissions import (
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


class TestBackend:
    """`IlifuOIDCAuthenticationBackend`, called directly with fabricated claims."""

    @staticmethod
    def _backend() -> IlifuOIDCAuthenticationBackend:
        return IlifuOIDCAuthenticationBackend()

    def test_should_reject_claims_missing_a_subject(self) -> None:
        assert self._backend().verify_claims({'email': 'no-subject@example.ac.za'}) is False

    def test_should_accept_claims_that_have_a_subject(self) -> None:
        assert self._backend().verify_claims({'sub': 'user-1'}) is True

    def test_should_create_a_new_user_keyed_on_the_subject_claim(self) -> None:
        backend = self._backend()

        user = backend.create_user({'sub': 'sub-1', 'email': 'a@example.ac.za', 'name': 'A One'})

        assert user.username == 'sub-1'
        assert user.email == 'a@example.ac.za'
        assert user.first_name == 'A One'
        assert not user.groups.filter(name=ADMIN_GROUP_NAME).exists()

    def test_should_add_the_admin_group_when_claims_grant_admin(self) -> None:
        backend = self._backend()

        user = backend.create_user({'sub': 'sub-admin', 'groups': ['/ilifu-software-admin']})

        assert user.groups.filter(name=ADMIN_GROUP_NAME).exists()

    def test_should_find_an_existing_user_by_subject_never_by_email(self) -> None:
        # The whole point of matching on `sub`: an email address getting
        # reassigned or reused by the IdP must never make one person's
        # login resolve to a different person's account.
        backend = self._backend()
        user_a = backend.create_user({'sub': 'sub-a', 'email': 'shared@example.ac.za'})
        user_b = backend.create_user({'sub': 'sub-b', 'email': 'other@example.ac.za'})

        found = backend.filter_users_by_claims({'sub': 'sub-b', 'email': 'shared@example.ac.za'})

        assert list(found) == [user_b]
        assert user_a.pk != user_b.pk

    def test_should_revoke_the_admin_group_on_a_later_login_without_the_claim(self) -> None:
        # Sync must not only ever accrete privilege: a group removed in
        # Keycloak has to actually come off on the next login.
        backend = self._backend()
        user = backend.create_user({'sub': 'sub-x', 'groups': ['/ilifu-software-admin']})
        assert user.groups.filter(name=ADMIN_GROUP_NAME).exists()

        backend.update_user(user, {'sub': 'sub-x', 'groups': []})

        user.refresh_from_db()
        assert not user.groups.filter(name=ADMIN_GROUP_NAME).exists()

    def test_should_grant_the_admin_group_on_a_later_login_that_newly_carries_the_claim(
        self,
    ) -> None:
        backend = self._backend()
        user = backend.create_user({'sub': 'sub-z', 'groups': []})
        assert not user.groups.filter(name=ADMIN_GROUP_NAME).exists()

        backend.update_user(user, {'sub': 'sub-z', 'groups': ['/ilifu-software-admin']})

        user.refresh_from_db()
        assert user.groups.filter(name=ADMIN_GROUP_NAME).exists()

    def test_should_update_email_and_display_name(self) -> None:
        backend = self._backend()
        user = backend.create_user(
            {'sub': 'sub-y', 'email': 'old@example.ac.za', 'name': 'Old Name'}
        )

        backend.update_user(
            user, {'sub': 'sub-y', 'email': 'new@example.ac.za', 'name': 'New Name'}
        )

        user.refresh_from_db()
        assert user.email == 'new@example.ac.za'
        assert user.first_name == 'New Name'


class TestUserProfileSignal:
    """`accounts.apps.create_profile_for_new_user` — every user gets a profile for free."""

    def test_should_create_a_default_theme_profile_for_every_new_user(self) -> None:
        user = get_user_model().objects.create_user(username='someone-new')

        assert user.profile.theme == Theme.DARK

    def test_should_not_create_a_second_profile_on_a_later_save(self) -> None:
        user = get_user_model().objects.create_user(username='someone-else')
        user.first_name = 'Someone Else'
        user.save()

        assert UserProfile.objects.filter(user=user).count() == 1

    def test_should_describe_itself_by_user_and_theme(self) -> None:
        user = get_user_model().objects.create_user(username='str-test-user')

        assert str(user.profile) == f'{user.pk} → {Theme.DARK}'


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

    user = get_user_model().objects.get(username=ADMIN_USER.key)
    assert user.email == ADMIN_USER.email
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

    user = get_user_model().objects.get(username=PLAIN_USER.key)
    assert user_is_software_admin(user) is False
