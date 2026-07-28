"""Local development settings.

Reads `Settings` from the environment (falling back to the docker-compose
defaults defined in `base.Settings`), then relaxes debug and host checks so
the project runs comfortably on a developer machine.
"""

from ilifu_catalog.settings.base import Settings, django_settings_from

settings = Settings()

# `ilifu_catalog.devauth` stands in for Keycloak locally — see its module
# docstring. It is appended only here, never in `base.py`: `INSTALLED_APPS`
# is otherwise identical across every environment, and this is the one app
# that must never appear in `prod.py`'s. `DevAuthConfig.ready()` would raise
# `ImproperlyConfigured` immediately on startup if it were ever added there
# (`DEBUG` is hardcoded `False` in `prod.py`), which is the point. Built as a
# local dict first, rather than appending to the module's `INSTALLED_APPS`
# after `globals().update(...)`, so this reads as one explicit assignment
# instead of a name that only exists once the `globals().update()` above it
# has already run.
django_settings = django_settings_from(settings)
django_settings['INSTALLED_APPS'] = [*django_settings['INSTALLED_APPS'], 'ilifu_catalog.devauth']

globals().update(django_settings)

DEBUG = True
ALLOWED_HOSTS = ['*']

EMAIL_BACKEND = 'django.core.mail.backends.console.EmailBackend'
