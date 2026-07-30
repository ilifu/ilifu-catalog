"""Tests for `ilifu_catalog.devauth` — the in-process fake OIDC issuer.

Three concerns, each with its own test class:

- `TestCannotMountInProduction` proves the "impossible to enable in
  production" requirement directly, at three different layers: the mounting
  *decision* in `ilifu_catalog.urls` is a pure function that never returns
  devauth's routes when `debug=False`; the app's own `ready()` refuses to
  start under `DEBUG=False`; and — the strongest guarantee — even a urlconf
  that mounts devauth *unconditionally* (`tests.devauth_urlconf`) still
  refuses every request while `DEBUG` is false. That third layer is the one
  that matters: it means no single settings/urlconf mistake reopens this.
- `TestDevAuthEndpoints` exercises every endpoint's own behaviour under
  `DEBUG=True` via the real HTTP surface (`tests.devauth_urlconf`), proving
  the full authorize → token → userinfo round trip works and that devauth
  issues the same claim shape `accounts.claims` expects.
- `TestIssueIdToken` checks the signing helper directly, including that an
  expired token really does fail signature/claim verification — the same
  check a real Keycloak-issued token would fail in the same way.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import parse_qs, urlsplit

import jwt
import pytest
from django.core.exceptions import ImproperlyConfigured
from django.http import Http404
from django.test import Client, RequestFactory, override_settings
from django.urls import reverse

from ilifu_catalog.devauth import keys, views
from ilifu_catalog.devauth.apps import DevAuthConfig, assert_debug_enabled
from ilifu_catalog.devauth.fixtures import ADMIN_USER, FIXTURE_USERS, PLAIN_USER
from ilifu_catalog.urls import _devauth_urlpatterns

DEVAUTH_URLCONF = 'tests.devauth_urlconf'

#: Every claim the real ilifu realm sends. `devauth` must send these and no
#: more, so that a claim absent in production is absent in development too.
REALM_CLAIM_KEYS = frozenset(
    {'sub', 'email_verified', 'name', 'preferred_username', 'given_name', 'family_name', 'email'}
)


def _decode(token: str) -> dict[str, Any]:
    """Verify and decode a devauth-issued JWT against devauth's own JWKS."""
    signing_key = jwt.PyJWK(keys.jwks()['keys'][0]).key
    decoded: dict[str, Any] = jwt.decode(token, signing_key, algorithms=['RS256'])
    return decoded


class TestCannotMountInProduction:
    """The requirement this whole app exists to satisfy, proved three ways."""

    def test_should_mount_no_routes_when_debug_is_false(self) -> None:
        assert _devauth_urlpatterns(debug=False) == []

    def test_should_mount_routes_when_debug_is_true(self) -> None:
        patterns = _devauth_urlpatterns(debug=True)

        assert len(patterns) == 1
        assert patterns[0].pattern.match('dev-oidc/jwks') is not None

    def test_should_refuse_to_start_when_installed_with_debug_false(self) -> None:
        with override_settings(DEBUG=False), pytest.raises(ImproperlyConfigured):
            assert_debug_enabled()

    def test_should_start_cleanly_when_installed_with_debug_true(self) -> None:
        with override_settings(DEBUG=True):
            assert_debug_enabled()  # must not raise

    def test_should_refuse_to_start_via_ready_itself_with_debug_false(self) -> None:
        # `assert_debug_enabled` above is the check `DevAuthConfig.ready`
        # delegates to; this test proves `ready()` actually calls it, not
        # just that the helper function works in isolation.
        config = DevAuthConfig.create('ilifu_catalog.devauth')
        with override_settings(DEBUG=False), pytest.raises(ImproperlyConfigured):
            config.ready()

    def test_should_404_the_real_configured_url_under_default_test_settings(
        self, api_client: Client
    ) -> None:
        # Default test settings mirror production's DEBUG=False. devauth is
        # never mounted in `ilifu_catalog.urls` under these settings at all
        # — this is what the deployed app actually looks like.
        response = api_client.get('/dev-oidc/jwks')

        assert response.status_code == 404

    @pytest.mark.parametrize(
        ('method', 'path'),
        [
            ('get', 'dev-oidc/.well-known/openid-configuration'),
            ('get', 'dev-oidc/authorize?redirect_uri=https://x/&state=s'),
            ('post', 'dev-oidc/token'),
            ('get', 'dev-oidc/userinfo'),
            ('get', 'dev-oidc/jwks'),
        ],
    )
    def test_should_404_every_endpoint_when_debug_is_false_even_if_urls_mount_it_unconditionally(
        self, method: str, path: str
    ) -> None:
        # This is the strongest guarantee: even a urlconf mistake that
        # mounts devauth unconditionally (`tests.devauth_urlconf` does
        # exactly that) still can't serve a single real response once
        # `DEBUG` is false. The mounting decision in `ilifu_catalog.urls`
        # is not the only thing standing between this issuer and
        # production.
        with override_settings(ROOT_URLCONF=DEVAUTH_URLCONF, DEBUG=False):
            client = Client()
            response = getattr(client, method)(f'/{path}')

        assert response.status_code == 404


class TestDevAuthEndpoints:
    """Endpoint behaviour under `DEBUG=True`, via the real HTTP surface."""

    def test_should_serve_openid_configuration(self) -> None:
        with override_settings(ROOT_URLCONF=DEVAUTH_URLCONF, DEBUG=True):
            response = Client().get('/dev-oidc/.well-known/openid-configuration')

        assert response.status_code == 200
        body = response.json()
        assert body['issuer'].endswith('/dev-oidc')
        assert body['authorization_endpoint'].endswith('/dev-oidc/authorize')
        assert body['token_endpoint'].endswith('/dev-oidc/token')
        assert body['userinfo_endpoint'].endswith('/dev-oidc/userinfo')
        assert body['jwks_uri'].endswith('/dev-oidc/jwks')
        assert body['id_token_signing_alg_values_supported'] == ['RS256']

    def test_should_serve_a_jwks_document_shaped_for_pyjwt(self) -> None:
        with override_settings(ROOT_URLCONF=DEVAUTH_URLCONF, DEBUG=True):
            response = Client().get('/dev-oidc/jwks')

        assert response.status_code == 200
        body = response.json()
        [key] = body['keys']
        assert key['kty'] == 'RSA'
        assert key['kid'] == keys.KEY_ID
        assert key['alg'] == 'RS256'

    def test_should_render_a_picker_offering_every_fixture_user(self) -> None:
        with override_settings(ROOT_URLCONF=DEVAUTH_URLCONF, DEBUG=True):
            response = Client().get(
                '/dev-oidc/authorize',
                {
                    'client_id': 'dev-client',
                    'redirect_uri': 'https://app.example/callback/',
                    'state': 'xyz',
                    'nonce': 'abc',
                    'response_type': 'code',
                },
            )

        assert response.status_code == 200
        page = response.content.decode()
        for user in FIXTURE_USERS:
            assert user.key in page
            assert user.label in page

    def test_should_reject_authorize_when_redirect_uri_or_state_are_missing(self) -> None:
        with override_settings(ROOT_URLCONF=DEVAUTH_URLCONF, DEBUG=True):
            response = Client().get('/dev-oidc/authorize', {'client_id': 'dev-client'})

        assert response.status_code == 400

    def test_should_reject_authorize_submission_for_an_unknown_fixture_user(self) -> None:
        with override_settings(ROOT_URLCONF=DEVAUTH_URLCONF, DEBUG=True):
            client = Client()
            response = client.post(
                '/dev-oidc/authorize',
                {
                    'user_key': 'not-a-real-fixture-user',
                    'redirect_uri': 'https://app.example/callback/',
                    'state': 'xyz',
                },
            )

        assert response.status_code == 400

    def test_should_redirect_with_a_code_and_the_original_state_after_picking_a_user(self) -> None:
        with override_settings(ROOT_URLCONF=DEVAUTH_URLCONF, DEBUG=True):
            client = Client()
            response = client.post(
                '/dev-oidc/authorize',
                {
                    'user_key': PLAIN_USER.key,
                    'redirect_uri': 'https://app.example/callback/',
                    'state': 'the-original-state',
                    'nonce': 'the-nonce',
                },
            )

        assert response.status_code == 302
        parsed = urlsplit(response.url)  # type: ignore[attr-defined]
        assert parsed.path == '/callback/'
        query = parse_qs(parsed.query)
        assert query['state'] == ['the-original-state']
        assert 'code' in query

    def test_should_complete_a_full_authorize_token_userinfo_round_trip_for_the_admin_user(
        self,
    ) -> None:
        with override_settings(ROOT_URLCONF=DEVAUTH_URLCONF, DEBUG=True):
            client = Client()

            authorize_response = client.post(
                '/dev-oidc/authorize',
                {
                    'user_key': ADMIN_USER.key,
                    'redirect_uri': 'https://app.example/callback/',
                    'state': 's',
                    'nonce': 'n',
                },
            )
            code = parse_qs(urlsplit(authorize_response.url).query)['code'][0]  # type: ignore[attr-defined]

            token_response = client.post(
                '/dev-oidc/token',
                {
                    'grant_type': 'authorization_code',
                    'code': code,
                    'redirect_uri': 'https://app.example/callback/',
                    'client_id': 'dev-client',
                    'client_secret': 'dev-secret',
                },
            )
            assert token_response.status_code == 200
            token_body = token_response.json()
            assert token_body['token_type'] == 'Bearer'

            claims = _decode(token_body['id_token'])
            assert claims['sub'] == ADMIN_USER.key
            assert claims['nonce'] == 'n'
            # The fake issuer must emit the *real* realm's claim shape, key for
            # key. A fixture richer than production turns every "what if this
            # claim is missing" question into an untested branch — which is how
            # a group-membership admin path survived here for months while
            # being dead against a realm that sends no group claim at all.
            assert set(claims) >= REALM_CLAIM_KEYS
            assert 'groups' not in claims
            assert 'realm_access' not in claims

            userinfo_response = client.get(
                '/dev-oidc/userinfo',
                HTTP_AUTHORIZATION=f'Bearer {token_body["access_token"]}',
            )
            assert userinfo_response.status_code == 200
            assert userinfo_response.json()['sub'] == ADMIN_USER.key

    def test_should_reject_a_code_whose_user_key_no_longer_resolves_to_a_fixture_user(
        self,
    ) -> None:
        # Not reachable through the normal `/authorize` flow (a code is only
        # ever minted for a real fixture user), but `/token` still guards
        # against it defensively rather than trusting the code's contents.
        from ilifu_catalog.devauth import views as devauth_views

        devauth_views._AUTH_CODES['a-forged-code'] = ('not-a-real-fixture-user', None)
        with override_settings(ROOT_URLCONF=DEVAUTH_URLCONF, DEBUG=True):
            response = Client().post('/dev-oidc/token', {'code': 'a-forged-code'})

        assert response.status_code == 400
        assert response.json()['error'] == 'invalid_grant'

    def test_should_reject_reusing_an_authorization_code_a_second_time(self) -> None:
        with override_settings(ROOT_URLCONF=DEVAUTH_URLCONF, DEBUG=True):
            client = Client()
            authorize_response = client.post(
                '/dev-oidc/authorize',
                {
                    'user_key': PLAIN_USER.key,
                    'redirect_uri': 'https://app.example/callback/',
                    'state': 's',
                },
            )
            code = parse_qs(urlsplit(authorize_response.url).query)['code'][0]  # type: ignore[attr-defined]
            token_payload = {
                'grant_type': 'authorization_code',
                'code': code,
                'redirect_uri': 'https://app.example/callback/',
            }

            first = client.post('/dev-oidc/token', token_payload)
            second = client.post('/dev-oidc/token', token_payload)

        assert first.status_code == 200
        assert second.status_code == 400
        assert second.json()['error'] == 'invalid_grant'

    def test_should_reject_an_unknown_authorization_code(self) -> None:
        with override_settings(ROOT_URLCONF=DEVAUTH_URLCONF, DEBUG=True):
            response = Client().post('/dev-oidc/token', {'code': 'no-such-code'})

        assert response.status_code == 400
        assert response.json()['error'] == 'invalid_grant'

    def test_should_reject_userinfo_without_a_bearer_token(self) -> None:
        with override_settings(ROOT_URLCONF=DEVAUTH_URLCONF, DEBUG=True):
            response = Client().get('/dev-oidc/userinfo')

        assert response.status_code == 401

    def test_should_reject_userinfo_with_an_unrecognised_access_token(self) -> None:
        with override_settings(ROOT_URLCONF=DEVAUTH_URLCONF, DEBUG=True):
            response = Client().get(
                '/dev-oidc/userinfo', HTTP_AUTHORIZATION='Bearer not-a-real-token'
            )

        assert response.status_code == 401


class TestRequireDebugDirectly:
    """`views._require_debug` and each view, called directly, not through a urlconf."""

    def test_should_404_openid_configuration_view_when_debug_is_false(self) -> None:
        request = RequestFactory().get('/dev-oidc/.well-known/openid-configuration')
        with override_settings(DEBUG=False), pytest.raises(Http404):
            views.openid_configuration(request)

    def test_should_serve_openid_configuration_view_directly_when_debug_is_true(self) -> None:
        request = RequestFactory().get(
            '/dev-oidc/.well-known/openid-configuration', SERVER_NAME='testserver'
        )
        with override_settings(ROOT_URLCONF=DEVAUTH_URLCONF, DEBUG=True):
            response = views.openid_configuration(request)

        assert response.status_code == 200


class TestIssueIdToken:
    """`keys.issue_id_token` — the signing helper devauth's `/token` uses."""

    def test_should_issue_a_token_verifiable_against_devauths_own_jwks(self) -> None:
        token = keys.issue_id_token({'sub': 'someone'})

        decoded = _decode(token)

        assert decoded['sub'] == 'someone'

    def test_should_produce_a_token_that_fails_verification_once_expired(self) -> None:
        token = keys.issue_id_token({'sub': 'someone'}, expires_in=-10)

        with pytest.raises(jwt.ExpiredSignatureError):
            _decode(token)

    def test_should_reject_a_token_signed_with_a_different_key(self) -> None:
        # Simulates presenting a token that was never issued by this
        # devauth process at all — verification must fail on signature,
        # not silently accept it because the claims look plausible.
        from cryptography.hazmat.primitives.asymmetric import rsa

        other_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        forged = jwt.encode({'sub': 'attacker'}, other_key, algorithm='RS256')

        with pytest.raises(jwt.InvalidSignatureError):
            _decode(forged)


def test_reverse_of_devauth_routes_resolves_under_the_test_urlconf() -> None:
    with override_settings(ROOT_URLCONF=DEVAUTH_URLCONF, DEBUG=True):
        assert reverse('devauth:jwks') == '/dev-oidc/jwks'


class TestAuthorizePickerEscaping:
    """The picker echoes request parameters back into HTML; they must be escaped."""

    def test_should_escape_a_redirect_uri_that_tries_to_break_out_of_its_attribute(self) -> None:
        # `redirect_uri`/`state`/`nonce`/`client_id` arrive on the query
        # string, so anyone who can get a developer to follow a link supplies
        # them. Reflected unescaped, that is script execution on the origin
        # that hosts a fake OIDC issuer able to mint an
        # `ilifu-software-admin` token — the one page where an XSS is worth
        # more than the usual.
        hostile = '"><script>alert(1)</script>'

        with override_settings(ROOT_URLCONF=DEVAUTH_URLCONF, DEBUG=True):
            response = Client().get(
                '/dev-oidc/authorize',
                {'redirect_uri': hostile, 'state': hostile, 'nonce': hostile, 'client_id': hostile},
            )

        page = response.content.decode()
        assert response.status_code == 200
        assert '<script>alert(1)</script>' not in page
        assert '&lt;script&gt;' in page
