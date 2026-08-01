"""Production settings.

Unlike `dev.Settings`, `ProductionSettings` makes the security-sensitive
fields required: a deployment that omits `DJANGO_SECRET_KEY` or
`DJANGO_ALLOWED_HOSTS` must fail to start rather than silently fall back to
an insecure shared default. The same applies to every OIDC field: a
production deployment must point at the real Keycloak and a real client
secret, never at `base.Settings`'s devauth-shaped defaults.

`ILIFU_ADMIN_EMAILS` is required here for a slightly different reason than
the rest: its development default names a `devauth` fixture user who cannot
exist in production, so inheriting it would produce a site whose admin screen
is unreachable by every person alive, with nothing anywhere saying why.
Refusing to boot states the problem at the only moment anyone is watching.

`DEBUG = False` below is a hardcoded literal, not `settings.django_debug` —
this is what makes it impossible for a stray `DJANGO_DEBUG=1` in a
production `.env` to boot the stack in debug mode, and it is exactly the
property `ilifu_catalog.devauth` relies on to be unreachable here: nothing
in this module can ever mount it (see `ilifu_catalog.urls
._devauth_urlpatterns` and `catalog/tests/test_devauth.py`).
"""

from ilifu_catalog.settings.base import Settings, django_settings_from


class ProductionSettings(Settings):
    """`Settings` with no fallback for the fields production must set explicitly."""

    django_secret_key: str
    django_allowed_hosts: str
    oidc_rp_client_id: str
    oidc_rp_client_secret: str
    oidc_op_authorization_endpoint: str
    oidc_op_token_endpoint: str
    oidc_op_user_endpoint: str
    oidc_op_jwks_endpoint: str
    ilifu_admin_emails: str
    # Required for the same reason as the allow-list: their base defaults
    # (empty host → localhost:25, webmaster@localhost) can only produce a
    # deployment whose request notifications die in a Celery worker with
    # nothing anywhere saying why — this module hardcodes the real SMTP
    # backend below. Port, TLS mode and credentials keep their defaults
    # (587+STARTTLS, no auth), which are real for smtp-relay.gmail.com in
    # IP-allowlist mode.
    email_host: str
    default_from_email: str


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
