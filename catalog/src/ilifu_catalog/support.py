"""The accessors for the operator-facing contact points: `SUPPORT_EMAIL` and `DOCS_URL`.

django-stubs types `django.conf.settings` against Django's own
`global_settings`, and this project's settings modules build their
namespace with `globals().update(django_settings_from(...))` — nothing
static for the plugin to read — so any project-defined setting is an
error however real it is. Both settings are set on every environment
(`settings/base.py`, from the environment variables of the same names).

Reading `SUPPORT_EMAIL` lived as a per-module copy of the same
one-liner-plus-ignore in every screen module and the notification task;
this module narrows each `type: ignore` to a single site the way
`accounts.backends._admin_emails` does for `ILIFU_ADMIN_EMAILS`.
"""

from __future__ import annotations

from django.conf import settings


def support_email() -> str:
    return str(settings.SUPPORT_EMAIL)  # type: ignore[misc]


def docs_url() -> str:
    """Target of every screen's header `docs` link.

    A function, not an import-time constant, so `override_settings` in tests
    and a changed environment variable on a redeploy both take effect.
    """
    return str(settings.DOCS_URL)  # type: ignore[misc]
