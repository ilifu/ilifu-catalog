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
    redis_url='redis://localhost:6379/0',
    celery_broker_url='redis://localhost:6379/1',
    site_address=':80',
    support_email='support@ilifu.ac.za',
)

globals().update(django_settings_from(settings))

PASSWORD_HASHERS = ['django.contrib.auth.hashers.MD5PasswordHasher']

CELERY_TASK_ALWAYS_EAGER = True
CELERY_TASK_EAGER_PROPAGATES = True

EMAIL_BACKEND = 'django.core.mail.backends.locmem.EmailBackend'
