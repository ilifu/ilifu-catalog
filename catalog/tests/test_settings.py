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
    monkeypatch.setenv('DJANGO_ALLOWED_HOSTS', ' catalogue.ilifu.ac.za , www.ilifu.ac.za ')

    settings = Settings()

    assert settings.allowed_hosts == ['catalogue.ilifu.ac.za', 'www.ilifu.ac.za']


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
        'CONN_MAX_AGE': 60,
        'CONN_HEALTH_CHECKS': True,
    }


def test_should_hold_database_connections_open_between_requests_by_default() -> None:
    # CONN_MAX_AGE=0 (Django's default) opens a fresh Postgres connection per
    # request, so every request pays the TCP+auth handshake — and on a jittery
    # network a lost SYN turns that into a full second. Holding connections
    # caps that cost at once per minute per worker thread.
    assert django_settings_from(Settings())['DATABASES']['default']['CONN_MAX_AGE'] == 60


def test_should_health_check_held_connections_by_default() -> None:
    # A held connection can be silently broken (Postgres restart, network
    # drop). Without health checks the *next request* inherits the corpse and
    # errors; with them Django pings and replaces it at request start.
    assert django_settings_from(Settings())['DATABASES']['default']['CONN_HEALTH_CHECKS'] is True


def test_should_read_the_connection_max_age_when_set_as_an_env_var(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv('DB_CONN_MAX_AGE', '0')

    assert django_settings_from(Settings())['DATABASES']['default']['CONN_MAX_AGE'] == 0


def test_should_default_the_docs_url_to_the_ilifu_docs_site() -> None:
    assert django_settings_from(Settings())['DOCS_URL'] == 'https://docs.ilifu.ac.za'


def test_should_read_the_docs_url_when_set_as_an_env_var(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv('DOCS_URL', 'https://docs.example.org/software')

    assert django_settings_from(Settings())['DOCS_URL'] == 'https://docs.example.org/software'


def test_should_read_the_health_check_flag_when_set_as_an_env_var(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv('DB_CONN_HEALTH_CHECKS', '0')

    assert django_settings_from(Settings())['DATABASES']['default']['CONN_HEALTH_CHECKS'] is False


def test_should_bound_every_redis_socket_operation_with_a_timeout() -> None:
    """Both caches must carry socket timeouts, because gunicorn cannot help.

    Django's RedisCache sets no socket timeout, so a Redis TCP stall blocks
    the calling thread until the OS gives up — minutes — and under gthread
    `--timeout` only watches the per-process heartbeat, so it (correctly)
    never fires. Without these, one Redis stall can absorb the whole worker
    pool, thread by thread.
    """
    django_settings = django_settings_from(Settings())

    for alias in ('default', INGEST_CACHE_ALIAS):
        options = django_settings['CACHES'][alias]['OPTIONS']
        assert options['socket_connect_timeout'] == 2, alias
        assert options['socket_timeout'] == 2, alias


def test_should_export_smtp_connection_settings_when_configured() -> None:
    settings = Settings(
        email_host='smtp-relay.gmail.com',
        email_port=587,
        email_use_tls=True,
        email_host_user='catalogue',
        email_host_password='a-relay-password',
        default_from_email='catalogue@ilifu.ac.za',
    )

    django_settings = django_settings_from(settings)

    assert django_settings['EMAIL_HOST'] == 'smtp-relay.gmail.com'
    assert django_settings['EMAIL_PORT'] == 587
    assert django_settings['EMAIL_USE_TLS'] is True
    assert django_settings['EMAIL_USE_SSL'] is False
    assert django_settings['EMAIL_HOST_USER'] == 'catalogue'
    assert django_settings['EMAIL_HOST_PASSWORD'] == 'a-relay-password'
    assert django_settings['DEFAULT_FROM_EMAIL'] == 'catalogue@ilifu.ac.za'


def test_should_bound_every_smtp_send_with_a_socket_timeout_by_default() -> None:
    """Django's SMTP backend sets no socket timeout of its own, so a hung

    relay would otherwise hold the Celery worker process for as long as the
    OS keeps the socket alive — on the single-core production host that is
    the same process that applies ingest snapshots.
    """
    assert django_settings_from(Settings())['EMAIL_TIMEOUT'] == 10


def test_should_refuse_tls_and_ssl_together_when_both_are_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Django refuses this pair too — but only at send time, which after the

    move to a Celery task is post-response in a worker where nobody is
    watching. Refusing at boot states the problem while someone still is.
    """
    monkeypatch.setenv('EMAIL_USE_TLS', '1')
    monkeypatch.setenv('EMAIL_USE_SSL', '1')

    with pytest.raises(ValueError, match='EMAIL_USE_TLS and EMAIL_USE_SSL'):
        Settings()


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


def test_should_bound_the_broker_publish_when_the_broker_hangs_rather_than_refuses() -> None:
    """The request form's enqueue is guarded, but a guard only helps if the

    publish *returns*. A refused connection fails fast on its own; a hung
    broker (dropped packets, a wedged host) holds the socket for as long as
    the OS allows, multiplied by kombu's default three publish retries —
    the same unbounded-wait shape the async send removed from SMTP, back in
    the request path. Same two-second bounds as the cache aliases, and one
    quick publish retry rather than three: the caller is a human whose
    submit already succeeded, not a collector that can wait.
    """
    django_settings = django_settings_from(Settings())

    transport_options = django_settings['CELERY_BROKER_TRANSPORT_OPTIONS']
    assert transport_options['socket_connect_timeout'] == 2
    assert transport_options['socket_timeout'] == 2
    retry_policy = django_settings['CELERY_TASK_PUBLISH_RETRY_POLICY']
    assert retry_policy['max_retries'] == 1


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


def test_should_request_the_profile_scope_so_the_username_claims_arrive() -> None:
    """`preferred_username`, `name`, `given_name` and `family_name` need `profile`.

    mozilla-django-oidc defaults `OIDC_RP_SCOPES` to `'openid email'`, and all
    four of the claims this app stores a user's identity from are supplied by
    Keycloak's *`profile`* client scope. The ilifu realm currently has `profile`
    as a **default** client scope, which Keycloak applies whatever the request
    asks for — so the claims arrive today by configuration rather than by
    request. Demote it to optional and every user silently falls back to a
    UUID username.

    No other test can catch that: `devauth`'s `/userinfo` returns its whole
    fixture claim set regardless of the scopes asked for, exactly as the
    front-channel/back-channel bug above was invisible to the test client.

    `email` stays in the list because the admin allow-list decision needs it,
    and because mozilla's own `verify_claims` refuses an emailless login
    whenever `email` is in scope — which is why `accounts.backends` overrides
    that method rather than inheriting it.
    """
    scopes = django_settings_from(Settings())['OIDC_RP_SCOPES'].split()

    assert set(scopes) == {'openid', 'email', 'profile'}


def test_should_read_the_scopes_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """A typed field, not a literal — the project rule for every config value.

    The practical case: a realm that cannot grant `profile` answers
    `invalid_scope` to every authorize request, failing all logins. An
    environment override lets a deployment degrade to `openid email` while
    Keycloak is fixed, instead of patching code to recover.
    """
    monkeypatch.setenv('OIDC_RP_SCOPES', 'openid email')

    assert django_settings_from(Settings())['OIDC_RP_SCOPES'] == 'openid email'


@pytest.mark.parametrize('setting_name', ['OIDC_STORE_ACCESS_TOKEN', 'OIDC_STORE_ID_TOKEN'])
def test_should_not_store_oidc_tokens_in_the_session(setting_name: str) -> None:
    """Storing either token would put the email claim back into the database.

    This application deliberately persists no email address anywhere. Both of
    these default to `False` in mozilla-django-oidc, so the property holds
    today by inheritance — but enabling either writes a bearer token whose
    payload *contains* `email` into `django_session`, in Postgres, and would
    undo the whole no-stored-email design through a settings change that
    reviews as entirely unrelated to it.
    """
    assert not django_settings_from(Settings()).get(setting_name, False)


class TestAdminEmailAllowList:
    """`ILIFU_ADMIN_EMAILS` is the entire authorisation configuration.

    It is read the way compose reads it — from the environment — because that
    is the path a deployment exercises, and the failure it guards against is a
    variable that was set but never took effect.
    """

    def test_should_split_the_allow_list_on_commas(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv('ILIFU_ADMIN_EMAILS', 'one@example.ac.za,two@example.ac.za')

        assert Settings().admin_emails == ['one@example.ac.za', 'two@example.ac.za']

    def test_should_ignore_surrounding_whitespace_and_empty_entries(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv('ILIFU_ADMIN_EMAILS', ' one@example.ac.za , , two@example.ac.za ')

        assert Settings().admin_emails == ['one@example.ac.za', 'two@example.ac.za']

    def test_should_reject_the_configuration_when_the_allow_list_is_empty(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An empty list means nobody can ever reach the admin screen.

        Failing to boot is the right outcome: the alternative is a running
        site whose admin screen is unreachable by every person alive, with
        nothing anywhere saying why.
        """
        monkeypatch.setenv('ILIFU_ADMIN_EMAILS', ' , ')

        with pytest.raises(ValueError, match='at least one'):
            Settings()

    def test_should_reject_an_entry_that_cannot_be_an_address(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A typo'd entry can never match, and says nothing when it doesn't.

        Rejecting it at boot converts the silent failure ("I set the variable
        and I'm still not an admin") into a loud one.
        """
        monkeypatch.setenv('ILIFU_ADMIN_EMAILS', 'one@example.ac.za,not-an-address')

        with pytest.raises(ValueError, match='not-an-address'):
            Settings()

    def test_should_expose_the_allow_list_to_django(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # `delenv`: a bare `Settings()` reads the ambient environment, so an
        # exported ILIFU_ADMIN_EMAILS in the developer's shell would otherwise
        # decide what this test constructs.
        monkeypatch.delenv('ILIFU_ADMIN_EMAILS', raising=False)

        assert django_settings_from(Settings())['ILIFU_ADMIN_EMAILS'] == Settings().admin_emails

    def test_should_default_to_the_devauth_admin_fixture(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """So a fresh clone has a working admin without editing anything.

        `settings.base` cannot import `devauth` to derive this — see the
        `INGEST_CACHE_ALIAS` comment there for why settings never import an
        application module — so the literal is duplicated and this test is
        what keeps the two in agreement.
        """
        from ilifu_catalog.devauth.fixtures import ADMIN_USER

        monkeypatch.delenv('ILIFU_ADMIN_EMAILS', raising=False)

        assert Settings().admin_emails == [ADMIN_USER.email]


#: Every variable `ProductionSettings` declares without a default, with values
#: shaped like a real deployment's. Importing `settings.prod` instantiates the
#: model at module scope, so a complete environment is what "importable" means.
PROD_ENV = {
    'DJANGO_SECRET_KEY': 'a-production-secret-key',
    'DJANGO_ALLOWED_HOSTS': 'catalog.example.ac.za',
    'OIDC_RP_CLIENT_ID': 'ilifu-catalog',
    'OIDC_RP_CLIENT_SECRET': 'a-production-client-secret',
    'OIDC_OP_AUTHORIZATION_ENDPOINT': 'https://sso.example.ac.za/auth',
    'OIDC_OP_TOKEN_ENDPOINT': 'https://sso.example.ac.za/token',
    'OIDC_OP_USER_ENDPOINT': 'https://sso.example.ac.za/userinfo',
    'OIDC_OP_JWKS_ENDPOINT': 'https://sso.example.ac.za/certs',
    'ILIFU_ADMIN_EMAILS': 'admin@example.ac.za',
    'EMAIL_HOST': 'smtp-relay.example.ac.za',
    'DEFAULT_FROM_EMAIL': 'catalogue@example.ac.za',
}


class TestProductionRequiresTheFieldsWithUnusableDefaults:
    """A production deployment must not be able to boot half-configured.

    The admin allow-list defaults to a devauth fixture user who cannot exist
    in production; the mail settings default to Django's own
    `localhost:25` / `webmaster@localhost`, which in the container means every
    request notification dies in a worker where nobody is watching. Both are
    the same shape: a default that silently produces a broken deployment.

    These import `settings.prod` for real, because the guarantee lives in the
    *absence* of a default on the model — which only bites at instantiation,
    and `prod.py` instantiates at import time. Asserting on the class alone
    would pass even if someone gave the field a fallback.
    """

    @pytest.fixture(autouse=True)
    def _unimport_prod(self) -> object:
        """Keep the module out of `sys.modules` on both sides of each test.

        Without this, the first import wins and the second test reads a cached
        module built from the first test's environment.
        """
        import sys

        sys.modules.pop('ilifu_catalog.settings.prod', None)
        yield
        sys.modules.pop('ilifu_catalog.settings.prod', None)

    @staticmethod
    def _import_prod(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> object:
        import importlib

        for name in PROD_ENV:
            monkeypatch.delenv(name, raising=False)
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        return importlib.import_module('ilifu_catalog.settings.prod')

    def test_should_import_when_every_required_variable_is_set(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        prod = self._import_prod(monkeypatch, PROD_ENV)

        assert prod.ILIFU_ADMIN_EMAILS == ['admin@example.ac.za']  # type: ignore[attr-defined]
        assert prod.DEBUG is False  # type: ignore[attr-defined]

    def test_should_refuse_to_boot_without_the_admin_allow_list(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        without_allow_list = {
            name: value for name, value in PROD_ENV.items() if name != 'ILIFU_ADMIN_EMAILS'
        }

        with pytest.raises(ValueError, match='ilifu_admin_emails'):
            self._import_prod(monkeypatch, without_allow_list)

    def test_should_refuse_to_boot_without_an_email_host(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        without_email_host = {
            name: value for name, value in PROD_ENV.items() if name != 'EMAIL_HOST'
        }

        with pytest.raises(ValueError, match='email_host'):
            self._import_prod(monkeypatch, without_email_host)

    def test_should_refuse_to_boot_without_a_from_address(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        without_from_address = {
            name: value for name, value in PROD_ENV.items() if name != 'DEFAULT_FROM_EMAIL'
        }

        with pytest.raises(ValueError, match='default_from_email'):
            self._import_prod(monkeypatch, without_from_address)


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
