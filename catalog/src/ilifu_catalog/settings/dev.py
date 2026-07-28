"""Local development settings.

Reads `Settings` from the environment (falling back to the docker-compose
defaults defined in `base.Settings`), then relaxes debug and host checks so
the project runs comfortably on a developer machine.
"""

from ilifu_catalog.settings.base import Settings, django_settings_from

settings = Settings()

globals().update(django_settings_from(settings))

DEBUG = True
ALLOWED_HOSTS = ['*']

EMAIL_BACKEND = 'django.core.mail.backends.console.EmailBackend'
