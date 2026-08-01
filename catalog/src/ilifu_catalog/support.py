"""The one accessor for `settings.SUPPORT_EMAIL`.

django-stubs types `django.conf.settings` against Django's own
`global_settings`, and this project's settings modules build their
namespace with `globals().update(django_settings_from(...))` — nothing
static for the plugin to read — so any project-defined setting is an
error however real it is. `SUPPORT_EMAIL` is set on every environment
(`settings/base.py`, from the environment variable of the same name).

Reading it lived as a per-module copy of the same one-liner-plus-ignore in
every screen module and the notification task; this module narrows the
`type: ignore` to a single site the way `accounts.backends._admin_emails`
does for `ILIFU_ADMIN_EMAILS`.
"""

from __future__ import annotations

from django.conf import settings


def support_email() -> str:
    return str(settings.SUPPORT_EMAIL)  # type: ignore[misc]
