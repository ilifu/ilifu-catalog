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
    site_address: str = ':80'
    support_email: str = 'support@ilifu.ac.za'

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
            'django_htmx',
            'ilifu_catalog.software',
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
        ],
        'TEMPLATES': [
            {
                'BACKEND': 'django.template.backends.django.DjangoTemplates',
                'DIRS': [BASE_DIR / 'templates'],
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
        },
        'SESSION_ENGINE': 'django.contrib.sessions.backends.cache',
        'SESSION_CACHE_ALIAS': 'default',
        'CELERY_BROKER_URL': settings.celery_broker_url,
        'CELERY_RESULT_BACKEND': settings.redis_url,
        'CELERY_ACCEPT_CONTENT': ['json'],
        'CELERY_TASK_SERIALIZER': 'json',
        'CELERY_RESULT_SERIALIZER': 'json',
        'CELERY_TIMEZONE': 'Africa/Johannesburg',
        'STATIC_URL': 'static/',
        'STATIC_ROOT': BASE_DIR / 'staticfiles',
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
