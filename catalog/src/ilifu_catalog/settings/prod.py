"""Production settings.

Unlike `dev.Settings`, `ProductionSettings` makes the security-sensitive
fields required: a deployment that omits `DJANGO_SECRET_KEY` or
`DJANGO_ALLOWED_HOSTS` must fail to start rather than silently fall back to
an insecure shared default.
"""

from ilifu_catalog.settings.base import Settings, django_settings_from


class ProductionSettings(Settings):
    """`Settings` with no fallback for the fields production must set explicitly."""

    django_secret_key: str
    django_allowed_hosts: str


settings = ProductionSettings()

globals().update(django_settings_from(settings))

DEBUG = False

SESSION_COOKIE_SECURE = True
CSRF_COOKIE_SECURE = True
SECURE_SSL_REDIRECT = True
SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
SECURE_HSTS_SECONDS = 31536000
SECURE_HSTS_INCLUDE_SUBDOMAINS = True
SECURE_HSTS_PRELOAD = True

EMAIL_BACKEND = 'django.core.mail.backends.smtp.EmailBackend'
