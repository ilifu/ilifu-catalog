"""App configuration for the accounts app.

`ready()` wires a `post_save` receiver on the user model so every user —
created via OIDC login, `createsuperuser`, or a test factory — gets a
`UserProfile` row for free. It is a plain module-level function rather than
a method so it can be imported and asserted against directly in tests
without going through Django's signal-dispatch machinery.
"""

from __future__ import annotations

from typing import Any

from django.apps import AppConfig
from django.db.models.signals import post_save


class AccountsConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'ilifu_catalog.accounts'
    label = 'accounts'
    verbose_name = 'Accounts'

    def ready(self) -> None:
        from django.contrib.auth import get_user_model

        post_save.connect(
            create_profile_for_new_user,
            sender=get_user_model(),
            dispatch_uid='ilifu_catalog.accounts.create_profile_for_new_user',
        )


def create_profile_for_new_user(
    *, sender: type, instance: Any, created: bool, **kwargs: Any
) -> None:
    """Give every newly created user a `UserProfile` with the default theme."""
    from ilifu_catalog.accounts.models import UserProfile

    if created:
        UserProfile.objects.get_or_create(user=instance)
