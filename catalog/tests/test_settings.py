"""Tests for the environment-variable contract in `ilifu_catalog.settings.base`.

These read the environment the way `dev.py` and `prod.py` do at import time,
which is the path compose and CI actually exercise — and the path that a test
constructing `Settings(...)` with explicit keyword arguments never touches.
"""

from urllib.parse import urlsplit

import pytest

from ilifu_catalog.settings.base import Settings, django_settings_from
from ilifu_catalog.software.snapshots import INGEST_CACHE_ALIAS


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


def test_should_accept_a_request_body_far_larger_than_djangos_default_by_default() -> None:
    # Django's own default is 2.5 MB, and a single module package can carry
    # far more than that in man page roff: `openmpi` alone is ~16 MB across
    # its four installed versions. Under the stock default, `request.body`
    # raises RequestDataTooBig and the collector — which correctly treats a
    # 4xx as "refused, do not retry" — abandons the whole scan.
    django_default_bytes = 2_621_440

    limit = django_settings_from(Settings())['DATA_UPLOAD_MAX_MEMORY_SIZE']

    assert limit > django_default_bytes


def test_should_read_the_request_body_limit_when_set_as_an_env_var(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv('DATA_UPLOAD_MAX_MEMORY_SIZE', '1048576')

    assert django_settings_from(Settings())['DATA_UPLOAD_MAX_MEMORY_SIZE'] == 1048576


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


def test_should_route_celery_the_cache_and_ingest_staging_to_separate_redis_databases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Three consumers, three logical databases, none able to evict another.

    Ingest staging is the one that matters: a snapshot in flight is far larger
    than everything else cached, so sharing a database with it means a scan can
    push out the application cache — and it is the only cached value whose loss
    is not self-correcting within the request that noticed.
    """
    monkeypatch.setenv('REDIS_URL', 'redis://redis:6379/0')
    monkeypatch.setenv('CELERY_BROKER_URL', 'redis://redis:6379/1')
    monkeypatch.setenv('INGEST_REDIS_URL', 'redis://redis:6379/2')

    django_settings = django_settings_from(Settings())

    assert django_settings['CACHES']['default']['LOCATION'] == 'redis://redis:6379/0'
    assert django_settings['CELERY_BROKER_URL'] == 'redis://redis:6379/1'
    assert django_settings['CACHES'][INGEST_CACHE_ALIAS]['LOCATION'] == 'redis://redis:6379/2'


def test_should_keep_sessions_readable_when_the_cache_loses_everything() -> None:
    """Sessions must not be a pure-cache value.

    They were, which meant any event costing Redis its keys signed out every
    user at once — a restart (nothing here configures persistence), an
    eviction under the memory pressure a large scan routinely creates, or an
    operator clearing a stale page. `cached_db` keeps the cache on the read
    path but puts the record of truth in Postgres.
    """
    django_settings = django_settings_from(Settings())

    assert django_settings['SESSION_ENGINE'] == 'django.contrib.sessions.backends.cached_db'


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


def test_should_point_back_channel_oidc_endpoints_at_the_app_itself_by_default() -> None:
    """The token/userinfo/jwks endpoints are fetched by Django, not by the browser.

    Only the authorization endpoint is front-channel: the browser follows a
    redirect to it, so it must carry the origin the *user* types. The other
    three are back-channel — `mozilla_django_oidc` calls them with `requests`
    from inside the app server, where the browser-facing origin is Caddy on
    port 80 in a different container and simply refuses the connection.

    Getting this wrong produces a login that reaches the identity provider,
    renders its picker, redirects back with a valid code, and only then 500s on
    the callback — which is exactly what shipped, because every auth test uses
    Django's test client and never makes a real back-channel request.
    """
    settings = Settings()

    front_channel = urlsplit(settings.oidc_op_authorization_endpoint)
    assert front_channel.netloc == 'localhost', (
        'the browser must be redirected to the origin the user typed'
    )

    for endpoint in (
        settings.oidc_op_token_endpoint,
        settings.oidc_op_user_endpoint,
        settings.oidc_op_jwks_endpoint,
    ):
        back_channel = urlsplit(endpoint)
        assert back_channel.port is not None, (
            f'{endpoint} has no explicit port, so it resolves to the proxy on :80 '
            f'which the app server cannot reach from inside its own container'
        )
        assert back_channel.netloc != front_channel.netloc


@pytest.mark.parametrize('setting_name', ['LOGIN_REDIRECT_URL', 'LOGOUT_REDIRECT_URL'])
def test_should_resolve_the_post_auth_redirect_targets_to_a_real_view(setting_name: str) -> None:
    """Signing in must not land the user on a 404.

    Nothing is mounted at '/', so a redirect target of '/' means a successful
    login ends on a Not Found page — the first thing a new user sees. No test
    caught it because they all assert the callback returns 302 and never follow
    where it points.
    """
    from django.urls import resolve

    target = django_settings_from(Settings())[setting_name]

    resolve(target)  # raises Resolver404 if nothing is mounted there
