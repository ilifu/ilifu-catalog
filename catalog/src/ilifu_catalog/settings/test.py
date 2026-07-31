"""Settings for the automated test suite.

Every value is passed explicitly rather than read from the ambient
environment: passing keyword arguments to a pydantic-settings model takes
precedence over environment variables, so the test suite is deterministic
even on a machine that has `DATABASE_URL` and friends exported for
docker-compose.
"""

from ilifu_catalog.settings.base import Settings, django_settings_from

settings = Settings(
    django_secret_key='test-secret-key-not-for-production',
    django_debug=False,
    django_allowed_hosts='testserver,localhost',
    database_url='postgresql://ilifu:ilifu@localhost:5432/ilifu_catalog_test',
    # Logical databases 3–5, deliberately clear of the 0–2 that `.env.example`
    # gives the dev stack. The suite flushes its caches freely — the revoke
    # command's test proves a real FLUSHDB — and several fixtures clear the
    # ingest alias, so sharing numbers with a running dev stack would wipe a
    # developer's caches mid-run.
    redis_url='redis://localhost:6379/3',
    celery_broker_url='redis://localhost:6379/4',
    ingest_redis_url='redis://localhost:6379/5',
    site_address=':80',
    support_email='support@ilifu.ac.za',
    # Matches `devauth.fixtures.ADMIN_USER.email`, so the devauth round-trip
    # test in `test_auth_flow.py` still proves that signing in as the admin
    # fixture actually earns the `ilifu-software-admin` group. Tests that need
    # a different allow-list use `override_settings(ILIFU_ADMIN_EMAILS=[...])`.
    ilifu_admin_emails='werner.groenewald@example.ac.za',
)

globals().update(django_settings_from(settings))

# The production `staticfiles` backend is whitenoise's
# CompressedManifestStaticFilesStorage, which resolves every `{% static %}`
# reference against a manifest built by `collectstatic` — a build step the
# test suite never runs. Tests use plain, un-hashed storage instead, so a
# template that references a real file under STATICFILES_DIRS resolves it
# directly without needing a manifest to exist.
STORAGES['staticfiles'] = {  # noqa: F821 -- STORAGES comes from the globals().update() above
    'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage',
}

PASSWORD_HASHERS = ['django.contrib.auth.hashers.MD5PasswordHasher']

CELERY_TASK_ALWAYS_EAGER = True
CELERY_TASK_EAGER_PROPAGATES = True

EMAIL_BACKEND = 'django.core.mail.backends.locmem.EmailBackend'
