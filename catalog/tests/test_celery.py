"""Tests for the Celery application object.

`docker compose` starts the worker and beat services with
`celery -A ilifu_catalog.celery:app`, so the module must be importable and the
app must pick its broker up from Django's settings via the CELERY_ namespace.
"""

from django.conf import settings

from ilifu_catalog.celery import app


def test_should_name_the_celery_app_after_the_project() -> None:
    assert app.main == 'ilifu_catalog'


def test_should_read_the_broker_url_from_django_settings_when_configured() -> None:
    assert app.conf.broker_url == settings.CELERY_BROKER_URL


def test_should_accept_only_json_payloads_when_configured() -> None:
    assert app.conf.accept_content == ['json']
