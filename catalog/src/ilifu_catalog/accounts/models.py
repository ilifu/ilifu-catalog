"""Per-user preferences for the ilifu Software Catalog.

Deliberately minimal: `UserProfile` stores the theme preference and nothing
else. `ilifu_catalog.theming.theme_for_request` reads `user.profile.theme`
(by duck typing, not by importing this module) and feeds it to
`resolve_theme` as the highest-precedence input, on every authenticated
screen — this module is the other half of that contract. Admin
status is *not* duplicated here as a flag: it lives entirely in Django's own
`auth.Group` membership (see `accounts.backends` and `accounts.permissions`),
so this table never grows into a dumping ground for state that already has a
proper home.
"""

from __future__ import annotations

from django.conf import settings
from django.db import models


class Theme(models.TextChoices):
    """The three shipped design-system themes.

    Values match `ilifu_catalog.theming.VALID_THEMES` exactly; that module
    owns the canonical set; these choices exist for admin/form display and
    data-integrity, not as a second source of truth.
    """

    DARK = 'dark', 'Dark (terminal)'
    IDIA = 'idia', 'IDIA'
    AMBER = 'amber', 'Amber'


class UserProfile(models.Model):
    """A signed-in user's stored theme preference.

    Created automatically for every user via a `post_save` receiver (see
    `accounts.apps.AccountsConfig.ready`), so `request.user.profile` is safe
    to dereference for any authenticated user without a defensive
    `get_or_create` at every call site.
    """

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='profile'
    )
    theme = models.CharField(max_length=10, choices=Theme.choices, default=Theme.DARK)

    def __str__(self) -> str:
        return f'{self.user_id} → {self.theme}'
