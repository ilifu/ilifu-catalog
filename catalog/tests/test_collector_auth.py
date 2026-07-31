"""Tests for the collector's bearer-token authentication boundary.

Two layers are exercised deliberately. `TestCollectorTokenAuthUnit` calls
`CollectorTokenAuth.authenticate` directly — fast, and isolates the auth
decision itself from ninja's request plumbing. `TestIngestEndpointAuthBoundary`
goes through the real HTTP endpoint, because the status code ninja actually
sends back (401 vs 403) is part of the collector's contract, not just an
implementation detail of `auth.py`.

`CollectorToken` has no `is_active`/`revoked_at` flag (see `models.py`, not
owned here) — a token is revoked by deleting its row, which is why
`test_should_reject_when_token_has_been_revoked` deletes rather than flags.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

import pytest
from django.test import Client, RequestFactory

from ilifu_catalog.software.auth import CollectorTokenAuth
from ilifu_catalog.software.models import CollectorToken, ScanRoot, SoftwareKind, hash_token

pytestmark = pytest.mark.django_db

MODULE_ROOT = '/software/modules'
SNAPSHOTS_URL = '/api/ingest/snapshots'


def _scan_root(path: str = MODULE_ROOT) -> ScanRoot:
    return ScanRoot.objects.create(path=path, kind=SoftwareKind.MODULE)


def _issue_token(
    *, name: str = 'login-node-collector', scan_root: ScanRoot | None = None
) -> tuple[CollectorToken, str]:
    token, raw_token = CollectorToken.issue(name=name)
    if scan_root is not None:
        token.allowed_roots.add(scan_root)
    return token, raw_token


def _open_payload(root: str = MODULE_ROOT) -> dict[str, object]:
    return {
        'root': root,
        'kind': 'module',
        'scanned_at': datetime(2026, 7, 28, 9, 0, tzinfo=UTC).isoformat(),
        'collector_version': '1.2.3',
    }


class TestCollectorTokenAuthUnit:
    """Direct calls against `CollectorTokenAuth.authenticate`."""

    @staticmethod
    def _request() -> object:
        return RequestFactory().post(SNAPSHOTS_URL)

    def test_should_authenticate_when_token_is_valid(self) -> None:
        token, raw_token = _issue_token()
        result = CollectorTokenAuth().authenticate(self._request(), raw_token)
        assert result == token

    def test_should_reject_when_token_is_empty_string(self) -> None:
        assert CollectorTokenAuth().authenticate(self._request(), '') is None

    def test_should_reject_when_token_is_unknown(self) -> None:
        _issue_token()
        assert CollectorTokenAuth().authenticate(self._request(), 'not-a-real-token') is None

    def test_should_reject_when_token_is_a_near_miss(self) -> None:
        _token, raw_token = _issue_token()
        garbled = raw_token[:-1] + ('a' if raw_token[-1] != 'a' else 'b')
        assert CollectorTokenAuth().authenticate(self._request(), garbled) is None

    def test_should_reject_when_token_has_been_revoked(self) -> None:
        token, raw_token = _issue_token()
        token.delete()
        assert CollectorTokenAuth().authenticate(self._request(), raw_token) is None

    def test_should_update_last_used_at_when_token_authenticates(self) -> None:
        _token, raw_token = _issue_token()
        moment = datetime(2026, 7, 28, 9, 0, tzinfo=UTC)
        auth = CollectorTokenAuth(clock=lambda: moment)

        result = auth.authenticate(self._request(), raw_token)

        assert result is not None
        result.refresh_from_db()
        assert result.last_used_at == moment

    def test_should_not_update_last_used_at_when_token_is_invalid(self) -> None:
        token, _raw_token = _issue_token()
        assert token.last_used_at is None

        CollectorTokenAuth().authenticate(self._request(), 'wrong-token')

        token.refresh_from_db()
        assert token.last_used_at is None


class TestTokenNeverStoredOrLoggedInPlaintext:
    def test_should_never_store_plaintext_token_in_database(self) -> None:
        token, raw_token = _issue_token()
        stored_row = CollectorToken.objects.get(pk=token.pk)
        assert stored_row.token_hash == hash_token(raw_token)
        assert raw_token != stored_row.token_hash
        assert raw_token not in stored_row.token_hash

    def test_should_never_log_plaintext_token_when_authenticating(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.DEBUG)
        _token, raw_token = _issue_token()

        CollectorTokenAuth().authenticate(RequestFactory().post(SNAPSHOTS_URL), raw_token)
        CollectorTokenAuth().authenticate(
            RequestFactory().post(SNAPSHOTS_URL), f'garbage-{raw_token}'
        )

        for record in caplog.records:
            assert raw_token not in record.getMessage()


class TestIngestEndpointAuthBoundary:
    """The same decisions, exercised through the real ingest endpoint."""

    @pytest.fixture
    def api_client(self) -> Client:
        return Client()

    def test_should_return_401_when_no_authorization_header_given(self, api_client: Client) -> None:
        response = api_client.post(
            SNAPSHOTS_URL, data=_open_payload(), content_type='application/json'
        )
        assert response.status_code == 401

    def test_should_return_401_when_authorization_scheme_is_not_bearer(
        self, api_client: Client
    ) -> None:
        response = api_client.post(
            SNAPSHOTS_URL,
            data=_open_payload(),
            content_type='application/json',
            HTTP_AUTHORIZATION='Basic dXNlcjpwYXNz',
        )
        assert response.status_code == 401

    def test_should_return_401_when_bearer_scheme_has_no_token(self, api_client: Client) -> None:
        response = api_client.post(
            SNAPSHOTS_URL,
            data=_open_payload(),
            content_type='application/json',
            HTTP_AUTHORIZATION='Bearer',
        )
        assert response.status_code == 401

    def test_should_return_401_when_token_is_malformed(self, api_client: Client) -> None:
        response = api_client.post(
            SNAPSHOTS_URL,
            data=_open_payload(),
            content_type='application/json',
            HTTP_AUTHORIZATION='Bearer not-a-real-token',
        )
        assert response.status_code == 401

    def test_should_return_401_when_token_has_been_revoked(self, api_client: Client) -> None:
        scan_root = _scan_root()
        token, raw_token = _issue_token(scan_root=scan_root)
        token.delete()

        response = api_client.post(
            SNAPSHOTS_URL,
            data=_open_payload(),
            content_type='application/json',
            HTTP_AUTHORIZATION=f'Bearer {raw_token}',
        )
        assert response.status_code == 401

    def test_should_return_403_when_token_is_valid_but_root_not_allowed(
        self, api_client: Client
    ) -> None:
        _scan_root()
        _token, raw_token = _issue_token(scan_root=None)

        response = api_client.post(
            SNAPSHOTS_URL,
            data=_open_payload(),
            content_type='application/json',
            HTTP_AUTHORIZATION=f'Bearer {raw_token}',
        )
        assert response.status_code == 403

    def test_should_return_403_when_token_is_scoped_to_a_different_root(
        self, api_client: Client
    ) -> None:
        _scan_root(MODULE_ROOT)
        other_root = _scan_root('/software/other-modules')
        _token, raw_token = _issue_token(scan_root=other_root)

        response = api_client.post(
            SNAPSHOTS_URL,
            data=_open_payload(MODULE_ROOT),
            content_type='application/json',
            HTTP_AUTHORIZATION=f'Bearer {raw_token}',
        )
        assert response.status_code == 403

    def test_should_return_200_when_token_is_valid_and_scoped_to_the_root(
        self, api_client: Client
    ) -> None:
        scan_root = _scan_root()
        _token, raw_token = _issue_token(scan_root=scan_root)

        response = api_client.post(
            SNAPSHOTS_URL,
            data=_open_payload(),
            content_type='application/json',
            HTTP_AUTHORIZATION=f'Bearer {raw_token}',
        )
        assert response.status_code == 200
        assert response.json()['snapshot_id'] >= 1


class TestDisabledRootRefusesIngest:
    """Unticking `enabled` on the admin screen must actually stop the root.

    It did not. `ScanRoot.enabled` was written by the admin screen and read by
    exactly one query — the one that flags roots for rescan — so a disabled
    root went on accepting and applying snapshots indefinitely. An admin who
    disables a root to stop it believes they have stopped it, which makes this
    an authorisation gap rather than a cosmetic one, and the documentation
    said so too: "to retire a root, delete or disable it on the admin screen".

    The refusal is a 403 and shares its wording with an out-of-scope root, on
    the reasoning already recorded in `_require_authorized`: the remedy is the
    same (ask an admin), and distinguishing the cases would tell an
    unauthorised token which roots exist.
    """

    @pytest.fixture
    def api_client(self) -> Client:
        return Client()

    def _open(self, api_client: Client, raw_token: str) -> int:
        response = api_client.post(
            SNAPSHOTS_URL,
            data=_open_payload(),
            content_type='application/json',
            HTTP_AUTHORIZATION=f'Bearer {raw_token}',
        )
        assert response.status_code == 200
        return int(response.json()['snapshot_id'])

    def test_should_refuse_to_open_a_snapshot_for_a_disabled_root(self, api_client: Client) -> None:
        scan_root = _scan_root()
        scan_root.enabled = False
        scan_root.save(update_fields=['enabled'])
        _token, raw_token = _issue_token(scan_root=scan_root)

        response = api_client.post(
            SNAPSHOTS_URL,
            data=_open_payload(),
            content_type='application/json',
            HTTP_AUTHORIZATION=f'Bearer {raw_token}',
        )

        assert response.status_code == 403

    def test_should_refuse_a_batch_for_a_root_disabled_mid_upload(self, api_client: Client) -> None:
        """Disabling takes effect immediately, not at the next snapshot.

        All three endpoints re-check, so a scan already in flight stops rather
        than completing into a root an admin has just switched off.
        """
        scan_root = _scan_root()
        _token, raw_token = _issue_token(scan_root=scan_root)
        snapshot_id = self._open(api_client, raw_token)

        scan_root.enabled = False
        scan_root.save(update_fields=['enabled'])

        response = api_client.post(
            f'{SNAPSHOTS_URL}/{snapshot_id}/packages',
            data={'batch_index': 0, 'packages': [], 'blobs': {}},
            content_type='application/json',
            HTTP_AUTHORIZATION=f'Bearer {raw_token}',
        )

        assert response.status_code == 403

    def test_should_refuse_to_complete_a_snapshot_for_a_disabled_root(
        self, api_client: Client
    ) -> None:
        scan_root = _scan_root()
        _token, raw_token = _issue_token(scan_root=scan_root)
        snapshot_id = self._open(api_client, raw_token)

        scan_root.enabled = False
        scan_root.save(update_fields=['enabled'])

        response = api_client.post(
            f'{SNAPSHOTS_URL}/{snapshot_id}/complete',
            data={'package_count': 0},
            content_type='application/json',
            HTTP_AUTHORIZATION=f'Bearer {raw_token}',
        )

        assert response.status_code == 403

    def test_should_accept_again_once_the_root_is_re_enabled(self, api_client: Client) -> None:
        """Disabling is a pause, not a retirement — that is what delete is for."""
        scan_root = _scan_root()
        scan_root.enabled = False
        scan_root.save(update_fields=['enabled'])
        _token, raw_token = _issue_token(scan_root=scan_root)

        scan_root.enabled = True
        scan_root.save(update_fields=['enabled'])

        response = api_client.post(
            SNAPSHOTS_URL,
            data=_open_payload(),
            content_type='application/json',
            HTTP_AUTHORIZATION=f'Bearer {raw_token}',
        )

        assert response.status_code == 200
