"""Tests for the /healthz liveness probe."""

import pytest
from django.test import Client


def test_should_return_http_200_when_healthz_is_requested(api_client: Client) -> None:
    response = api_client.get('/healthz')

    assert response.status_code == 200


def test_should_return_status_ok_json_when_healthz_is_requested(api_client: Client) -> None:
    response = api_client.get('/healthz')

    assert response.json() == {'status': 'ok'}


def test_should_not_query_the_database_when_healthz_is_requested(
    api_client: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    from django.db import connection

    def _fail_if_a_connection_is_opened(*args: object, **kwargs: object) -> None:
        raise AssertionError('healthz is a liveness probe and must not open a database connection')

    monkeypatch.setattr(connection, 'cursor', _fail_if_a_connection_is_opened)
    monkeypatch.setattr(connection, 'ensure_connection', _fail_if_a_connection_is_opened)

    response = api_client.get('/healthz')

    assert response.status_code == 200
