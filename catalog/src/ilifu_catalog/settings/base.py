"""Shared Django configuration for the ilifu Software Catalog.

This module defines the typed, validated `Settings` model that reads the
project's environment variable contract, plus `django_settings_from`, a pure
function that turns a `Settings` instance into the dict of Django settings
common to every environment.

It intentionally has no module-level side effects: it never instantiates
`Settings()` itself. Each concrete settings module (`dev`, `prod`, `test`)
builds its own `Settings` instance — reading the environment for `dev`/`prod`,
or passing explicit deterministic values for `test` — and merges the result of
`django_settings_from` into its own module globals. That keeps every
environment's configuration reproducible from its own module alone.
"""

import json
import logging
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from celery.schedules import (
    crontab,  # type: ignore[import-untyped]  # celery ships no py.typed marker
)
from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# catalog/src/ilifu_catalog/settings/base.py -> catalog/
BASE_DIR = Path(__file__).resolve().parent.parent.parent.parent


class Settings(BaseSettings):
    """The project's environment variable contract, typed and validated.

    Field names map case-insensitively onto the environment variables of the
    same name (e.g. `django_secret_key` reads `DJANGO_SECRET_KEY`). Defaults
    match the values used by docker-compose for local development, so the
    project runs out of the box without a `.env` file. Production tightens
    the fields that must never fall back to a shared default — see
    `ilifu_catalog.settings.prod.ProductionSettings`.
    """

    model_config = SettingsConfigDict(case_sensitive=False, extra='ignore')

    django_secret_key: str = 'insecure-secret-key-for-local-development-only'
    django_debug: bool = False
    # Held as the raw comma-separated string the environment contract
    # specifies, not as list[str]. pydantic-settings JSON-decodes any field
    # whose annotation is a complex type *before* validators run, so a
    # list[str] annotation makes DJANGO_ALLOWED_HOSTS=localhost,127.0.0.1
    # raise a JSONDecodeError that no `mode='before'` validator can intercept.
    # `allowed_hosts` below does the splitting instead.
    django_allowed_hosts: str = 'localhost,127.0.0.1'
    database_url: str = 'postgresql://ilifu:ilifu@db:5432/ilifu_catalog'
    redis_url: str = 'redis://redis:6379/0'
    celery_broker_url: str = 'redis://redis:6379/1'
    # Its own logical database, for the same reason the broker has one: a
    # snapshot in flight is far larger than everything else this application
    # caches put together (~1400 packages / ~4300 roff sources), and it is the
    # one cached value whose loss is not self-correcting. Separating it means
    # a flush of the application cache cannot discard an upload in progress,
    # and the two can be moved to separate Redis instances without touching
    # any code. See `software.snapshots`' module docstring.
    ingest_redis_url: str = 'redis://redis:6379/2'
    site_address: str = ':80'
    support_email: str = 'support@ilifu.ac.za'
    # Django's own default is 2.5 MB, which a real ingest batch exceeds many
    # times over: a batch carries whole man pages as raw roff, and `openmpi`
    # alone ships ~16 MB across its four installed versions. Above the limit
    # `request.body` raises RequestDataTooBig, and `collector.client` treats
    # the resulting 4xx as "refused, do not retry" — so the whole scan dies on
    # one package. Lowering the collector's batch size cannot help, because a
    # batch cannot be smaller than a single package.
    #
    # This also bounds the *decompressed* size of a gzipped upload. Django's
    # own check runs against CONTENT_LENGTH, which for a compressed request is
    # the size on the wire, so `software.middleware.GzipRequestMiddleware`
    # re-applies this figure while inflating rather than trusting the sender.
    #
    # NOTE: Django has no per-route form of this, so raising it for ingest
    # raises it for every browser-facing POST too, and `GzipRequestMiddleware`
    # reads `request.body` on `/api/ingest/*` *before* django-ninja
    # authenticates. An unauthenticated caller can therefore make the server
    # hold roughly 128 MB (compressed plus inflated) for the length of one
    # request. Bounded, and acceptable for a site whose ingest surface is
    # reachable only from cluster login nodes — but it is the reason this
    # number should not be raised further without a per-route check.
    data_upload_max_memory_size: int = 64 * 1024 * 1024

    # OIDC (Keycloak in production; `ilifu_catalog.devauth` in development —
    # see its module docstring). Defaults point at devauth's own routes, so
    # `docker compose up` authenticates out of the box exactly like every
    # other default in this class; `ProductionSettings` below removes every
    # one of these defaults so a real deployment cannot silently boot
    # pointed at a fake issuer or a shared placeholder client secret.
    oidc_rp_client_id: str = 'ilifu-catalog-dev'
    oidc_rp_client_secret: str = 'dev-client-secret-not-for-production'
    # NOTE: the authorization endpoint is FRONT-CHANNEL — the browser follows a redirect
    # to it, so it must carry the origin the user typed. The other three are BACK-CHANNEL:
    # mozilla_django_oidc fetches them with `requests` from inside the app server, where
    # the browser-facing origin is Caddy on :80 in a different container and refuses the
    # connection. localhost:8000 is the app talking to itself, which also holds when
    # someone runs `manage.py runserver` directly instead of through compose.
    # Against real Keycloak all four are externally reachable and this distinction
    # disappears — it only bites the in-process dev issuer.
    oidc_op_authorization_endpoint: str = 'http://localhost/dev-oidc/authorize'
    oidc_op_token_endpoint: str = 'http://localhost:8000/dev-oidc/token'
    oidc_op_user_endpoint: str = 'http://localhost:8000/dev-oidc/userinfo'
    oidc_op_jwks_endpoint: str = 'http://localhost:8000/dev-oidc/jwks'

    @field_validator('django_allowed_hosts')
    @classmethod
    def _reject_empty_host_list(cls, value: str) -> str:
        if not [host for host in value.split(',') if host.strip()]:
            raise ValueError('DJANGO_ALLOWED_HOSTS must name at least one host')
        return value

    @property
    def allowed_hosts(self) -> list[str]:
        """`DJANGO_ALLOWED_HOSTS` split into the list Django's ALLOWED_HOSTS expects."""
        return [host.strip() for host in self.django_allowed_hosts.split(',') if host.strip()]


def _parse_database_url(database_url: str) -> dict[str, str]:
    """Translate a `postgresql://` URL into Django's `DATABASES` entry shape."""
    parsed = urlparse(database_url)
    if parsed.scheme not in {'postgres', 'postgresql'}:
        raise ValueError(f'Unsupported DATABASE_URL scheme: {parsed.scheme!r}')
    return {
        'ENGINE': 'django.db.backends.postgresql',
        'NAME': parsed.path.lstrip('/'),
        'USER': parsed.username or '',
        'PASSWORD': parsed.password or '',
        'HOST': parsed.hostname or '',
        'PORT': str(parsed.port) if parsed.port else '',
    }


class JsonLogFormatter(logging.Formatter):
    """Render each log record as a single-line JSON object for stdout."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, str] = {
            'timestamp': self.formatTime(record, self.datefmt),
            'level': record.levelname,
            'logger': record.name,
            'message': record.getMessage(),
        }
        if record.exc_info:
            payload['exception'] = self.formatException(record.exc_info)
        return json.dumps(payload)


def django_settings_from(settings: Settings) -> dict[str, Any]:
    """Build the Django settings shared by every environment from `settings`."""
    return {
        'BASE_DIR': BASE_DIR,
        'SECRET_KEY': settings.django_secret_key,
        'DEBUG': settings.django_debug,
        'ALLOWED_HOSTS': settings.allowed_hosts,
        'SUPPORT_EMAIL': settings.support_email,
        'SITE_ADDRESS': settings.site_address,
        'DATA_UPLOAD_MAX_MEMORY_SIZE': settings.data_upload_max_memory_size,
        'ROOT_URLCONF': 'ilifu_catalog.urls',
        'WSGI_APPLICATION': 'ilifu_catalog.wsgi.application',
        'ASGI_APPLICATION': 'ilifu_catalog.asgi.application',
        'DEFAULT_AUTO_FIELD': 'django.db.models.BigAutoField',
        'INSTALLED_APPS': [
            'django.contrib.admin',
            'django.contrib.auth',
            'django.contrib.contenttypes',
            'django.contrib.sessions',
            'django.contrib.messages',
            'django.contrib.staticfiles',
            # Required — not optional — by `software.Package.search_vector`,
            # `software.Binary.search_vector` and their `GinIndex`es: Django's
            # `postgres.E005` system check is an *error*, so without this the
            # app refuses to boot (`manage.py check`, `manage.py migrate` in
            # docker/entrypoint.sh, gunicorn) even though the whole test suite
            # passes — Django creates the test database with
            # `run_syscheck=False`.
            'django.contrib.postgres',
            'django_htmx',
            'ilifu_catalog.software',
            'ilifu_catalog.requests_app',
            'ilifu_catalog.accounts',
        ],
        'MIDDLEWARE': [
            'django.middleware.security.SecurityMiddleware',
            'whitenoise.middleware.WhiteNoiseMiddleware',
            'django.contrib.sessions.middleware.SessionMiddleware',
            'django.middleware.common.CommonMiddleware',
            'django.middleware.csrf.CsrfViewMiddleware',
            'django.contrib.auth.middleware.AuthenticationMiddleware',
            'django.contrib.messages.middleware.MessageMiddleware',
            'django.middleware.clickjacking.XFrameOptionsMiddleware',
            'django_htmx.middleware.HtmxMiddleware',
            # Last, i.e. closest to the view: it only rewrites the request
            # body, so nothing above it has any interest in the result, and
            # running it late keeps the security and session layers ahead of
            # any work spent inflating a body.
            'ilifu_catalog.software.middleware.GzipRequestMiddleware',
        ],
        'TEMPLATES': [
            {
                'BACKEND': 'django.template.backends.django.DjangoTemplates',
                # ilifu_catalog itself (as opposed to ilifu_catalog.software)
                # is never registered in INSTALLED_APPS, so Django's
                # app_directories loader never looks inside
                # ilifu_catalog/templates/ on its own — it has to be listed
                # here explicitly.
                'DIRS': [BASE_DIR / 'src' / 'ilifu_catalog' / 'templates'],
                'APP_DIRS': True,
                'OPTIONS': {
                    'context_processors': [
                        'django.template.context_processors.debug',
                        'django.template.context_processors.request',
                        'django.contrib.auth.context_processors.auth',
                        'django.contrib.messages.context_processors.messages',
                    ],
                },
            },
        ],
        'DATABASES': {
            'default': _parse_database_url(settings.database_url),
        },
        'CACHES': {
            'default': {
                'BACKEND': 'django.core.cache.backends.redis.RedisCache',
                'LOCATION': settings.redis_url,
            },
            # Must stay equal to `software.snapshots.INGEST_CACHE_ALIAS`,
            # spelled as a literal rather than imported: a settings module
            # importing an application module inverts the load order Django
            # relies on. `test_settings.py` asserts the two agree, so a rename
            # on either side fails the suite instead of silently sending
            # staging back to the default cache.
            'ingest': {
                'BACKEND': 'django.core.cache.backends.redis.RedisCache',
                'LOCATION': settings.ingest_redis_url,
            },
        },
        # NOTE: `cached_db`, not `cache`. Sessions were pure-cache, which made
        # every signed-in user's session a Redis key with no copy anywhere
        # else — so any event that cost Redis its keys signed the entire user
        # base out: a restart (this deployment configures no persistence), an
        # eviction under memory pressure, or an operator flushing the cache to
        # clear a stale page. Ingest staging shares that instance and is
        # measured in hundreds of megabytes, which makes memory pressure a
        # routine consequence of a large scan rather than a rare accident.
        # `cached_db` keeps the same read path — the cache still answers
        # essentially every request — but the database is the record of truth,
        # so cache loss costs a query rather than a login.
        'SESSION_ENGINE': 'django.contrib.sessions.backends.cached_db',
        'SESSION_CACHE_ALIAS': 'default',
        'AUTHENTICATION_BACKENDS': [
            'ilifu_catalog.accounts.backends.IlifuOIDCAuthenticationBackend',
            # Kept, in that order, so `createsuperuser`/the Django admin
            # login form (username+password, no OIDC round trip) still
            # works for a break-glass local account — OIDC is tried first
            # for every login attempt, this is only a fallback.
            'django.contrib.auth.backends.ModelBackend',
        ],
        # Reversed by name (`oidc_authentication_init`), not by path — see
        # `accounts/urls.py` for why that name resolves unnamespaced.
        'LOGIN_URL': 'oidc_authentication_init',
        # The root serves the catalog to a signed-in user and the public list
        # to an anonymous one, so it is the correct destination for both
        # directions — a login lands on the catalogue, a logout on the public
        # list, with no branch needed here.
        'LOGIN_REDIRECT_URL': '/',
        'LOGOUT_REDIRECT_URL': '/',
        'OIDC_RP_CLIENT_ID': settings.oidc_rp_client_id,
        'OIDC_RP_CLIENT_SECRET': settings.oidc_rp_client_secret,
        'OIDC_RP_SIGN_ALGO': 'RS256',
        'OIDC_OP_AUTHORIZATION_ENDPOINT': settings.oidc_op_authorization_endpoint,
        'OIDC_OP_TOKEN_ENDPOINT': settings.oidc_op_token_endpoint,
        'OIDC_OP_USER_ENDPOINT': settings.oidc_op_user_endpoint,
        'OIDC_OP_JWKS_ENDPOINT': settings.oidc_op_jwks_endpoint,
        'CELERY_BROKER_URL': settings.celery_broker_url,
        'CELERY_RESULT_BACKEND': settings.redis_url,
        'CELERY_ACCEPT_CONTENT': ['json'],
        'CELERY_TASK_SERIALIZER': 'json',
        'CELERY_RESULT_SERIALIZER': 'json',
        'CELERY_TIMEZONE': 'Africa/Johannesburg',
        # Keeps the public list's cache warm — see
        # `software.tasks_public.regenerate_public_list_cache` and the
        # handoff README's "list regenerated nightly" for the public
        # (anonymous) screen. 02:00 local time: overnight, well clear of
        # both the evening scan window and the morning's first requests.
        'CELERY_BEAT_SCHEDULE': {
            'regenerate-public-list-cache-nightly': {
                'task': 'ilifu_catalog.software.regenerate_public_list_cache',
                'schedule': crontab(hour=2, minute=0),
            },
        },
        'STATIC_URL': 'static/',
        'STATIC_ROOT': BASE_DIR / 'staticfiles',
        # Same reasoning as TEMPLATES DIRS above: ilifu_catalog/static/ sits
        # next to, not inside, the one registered app, so the
        # AppDirectoriesFinder alone would never find it.
        'STATICFILES_DIRS': [BASE_DIR / 'src' / 'ilifu_catalog' / 'static'],
        'STORAGES': {
            'default': {
                'BACKEND': 'django.core.files.storage.FileSystemStorage',
            },
            'staticfiles': {
                'BACKEND': 'whitenoise.storage.CompressedManifestStaticFilesStorage',
            },
        },
        'LANGUAGE_CODE': 'en-us',
        'TIME_ZONE': 'Africa/Johannesburg',
        'USE_I18N': True,
        'USE_TZ': True,
        'LOGGING': {
            'version': 1,
            'disable_existing_loggers': False,
            'formatters': {
                'structured': {
                    '()': 'ilifu_catalog.settings.base.JsonLogFormatter',
                },
            },
            'handlers': {
                'stdout': {
                    'class': 'logging.StreamHandler',
                    'stream': 'ext://sys.stdout',
                    'formatter': 'structured',
                },
            },
            'root': {
                'handlers': ['stdout'],
                'level': 'INFO',
            },
            'loggers': {
                'django': {
                    'handlers': ['stdout'],
                    'level': 'INFO',
                    'propagate': False,
                },
            },
        },
    }
