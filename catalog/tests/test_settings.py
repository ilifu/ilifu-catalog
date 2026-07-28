"""Tests for the environment-variable contract in `ilifu_catalog.settings.base`.

These read the environment the way `dev.py` and `prod.py` do at import time,
which is the path compose and CI actually exercise — and the path that a test
constructing `Settings(...)` with explicit keyword arguments never touches.
"""

import pytest

from ilifu_catalog.settings.base import Settings, django_settings_from


def test_should_split_allowed_hosts_when_read_as_a_comma_separated_env_var(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv('DJANGO_ALLOWED_HOSTS', 'localhost,127.0.0.1,web')

    settings = Settings()

    assert settings.allowed_hosts == ['localhost', '127.0.0.1', 'web']


def test_should_ignore_surrounding_whitespace_when_splitting_allowed_hosts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv('DJANGO_ALLOWED_HOSTS', ' catalog.ilifu.ac.za , www.ilifu.ac.za ')

    settings = Settings()

    assert settings.allowed_hosts == ['catalog.ilifu.ac.za', 'www.ilifu.ac.za']


def test_should_reject_the_configuration_when_allowed_hosts_names_no_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv('DJANGO_ALLOWED_HOSTS', ' , ')

    with pytest.raises(ValueError, match='at least one host'):
        Settings()


def test_should_read_debug_as_a_flag_when_set_to_one(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv('DJANGO_DEBUG', '1')

    assert Settings().django_debug is True


def test_should_read_debug_as_a_flag_when_set_to_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv('DJANGO_DEBUG', '0')

    assert Settings().django_debug is False


def test_should_build_the_django_database_entry_when_given_the_compose_database_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv('DATABASE_URL', 'postgresql://ilifu:ilifu@db:5432/ilifu_catalog')

    databases = django_settings_from(Settings())['DATABASES']

    assert databases['default'] == {
        'ENGINE': 'django.db.backends.postgresql',
        'NAME': 'ilifu_catalog',
        'USER': 'ilifu',
        'PASSWORD': 'ilifu',
        'HOST': 'db',
        'PORT': '5432',
    }


def test_should_reject_the_configuration_when_the_database_url_is_not_postgres(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv('DATABASE_URL', 'mysql://ilifu:ilifu@db:3306/ilifu_catalog')

    with pytest.raises(ValueError, match='Unsupported DATABASE_URL scheme'):
        django_settings_from(Settings())


def test_should_route_celery_and_the_cache_to_separate_redis_databases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv('REDIS_URL', 'redis://redis:6379/0')
    monkeypatch.setenv('CELERY_BROKER_URL', 'redis://redis:6379/1')

    django_settings = django_settings_from(Settings())

    assert django_settings['CACHES']['default']['LOCATION'] == 'redis://redis:6379/0'
    assert django_settings['CELERY_BROKER_URL'] == 'redis://redis:6379/1'


def test_should_pass_djangos_own_system_checks_with_no_errors() -> None:
    """`manage.py check` must be clean, because every deploy step runs it.

    `docker/entrypoint.sh` runs `manage.py migrate --noinput` and
    `collectstatic`, and gunicorn boots the WSGI app — all of which run
    Django's system checks and refuse to start on an `ERROR`. The test suite
    does *not* catch that on its own: Django creates the test database with
    `run_syscheck=False`, so a check error that makes the real application
    unbootable leaves every test passing.
    """
    from django.core.checks import Error, run_checks

    errors = [issue for issue in run_checks() if isinstance(issue, Error)]

    assert errors == [], '\n'.join(str(error) for error in errors)
