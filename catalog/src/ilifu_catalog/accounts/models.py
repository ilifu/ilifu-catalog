"""Per-user state for the ilifu Software Catalog: a preference, and an identity.

Two small tables, deliberately kept apart.

`UserProfile` stores the theme preference and nothing else.
`ilifu_catalog.theming.theme_for_request` reads `user.profile.theme` (by duck
typing, not by importing this module) and feeds it to `resolve_theme` as the
highest-precedence input, on every authenticated screen — this module is the
other half of that contract. Admin status is *not* duplicated here as a flag:
it lives entirely in Django's own `auth.Group` membership (see
`accounts.backends` and `accounts.permissions`), so this table never grows
into a dumping ground for state that already has a proper home.

`OIDCIdentity` stores the Keycloak subject, and is a separate table rather
than a column on `UserProfile` for three reasons, in ascending order of how
much trouble the alternative causes:

1. `UserProfile` is theme-only by design — see the paragraph above, which
   would stop being true.
2. Every `UserProfile` is created by a `post_save` receiver that has no
   access to the claims, so a `subject` column there could not be populated
   at the moment the row is written.
3. Which means it would have to be nullable *and* unique, and a nullable
   unique key is a poor way to express "this is the durable identity every
   OIDC login is matched on".

A break-glass `createsuperuser` account simply has no `OIDCIdentity` row, and
that is the correct representation: it is reachable only by password, through
`ModelBackend`, and no Keycloak subject should ever resolve onto it.

Never store the email address here or anywhere else. See `accounts.claims`.
"""

from __future__ import annotations

from django.conf import settings
from django.db import models


class Theme(models.TextChoices):
    """The shipped design-system themes.

    Values match `ilifu_catalog.theming.VALID_THEMES` exactly; that module
    owns the canonical set; these choices exist for admin/form display and
    data-integrity, not as a second source of truth.
    """

    DARK = 'dark', 'Dark (terminal)'
    IDIA = 'idia', 'IDIA'
    AMBER = 'amber', 'Amber'
    DRACULA = 'dracula', 'Dracula'
    TOKYO_NIGHT = 'tokyo-night', 'Tokyo Night'
    ONE_DARK_PRO = 'one-dark-pro', 'One Dark Pro'
    GITHUB_DARK = 'github-dark', 'GitHub Dark'
    GITHUB_LIGHT = 'github-light', 'GitHub Light'
    SYNTHWAVE_84 = 'synthwave-84', "Synthwave '84"
    # Classic Monokai — the freely-reused 2006 colour scheme — not the
    # commercial "Monokai Pro" product, whose palette and name are
    # proprietary (monokai.pro/license).
    MONOKAI = 'monokai', 'Monokai'
    CATPPUCCIN = 'catppuccin', 'Catppuccin (Mocha)'
    ATOM_ONE_LIGHT = 'atom-one-light', 'Atom One Light'
    AYU_LIGHT = 'ayu-light', 'Ayu Light'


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
    # `''` is "never explicitly chose" (hence `blank=True`), so the row
    # tracks `theming.DEFAULT_THEME` until the user picks from the theme
    # menu — a default stored per row would pin whatever reigned at signup
    # forever. `set_theme` only writes members of `VALID_THEMES`, so a
    # stored name is always a deliberate pick.
    theme = models.CharField(max_length=20, choices=Theme.choices, default='', blank=True)

    def __str__(self) -> str:
        return f'{self.user_id} → {self.theme or "(default)"}'


class OIDCIdentity(models.Model):
    """The Keycloak subject (`sub`) a user is matched on at every login.

    `subject` is the durable key, not `User.username`: the username is
    Keycloak's `preferred_username`, which is mutable and in principle
    reassignable, whereas `sub` is the one claim OIDC guarantees is stable and
    unique per issuer/client pair. `accounts.backends` writes this row once, at
    account creation, and thereafter only ever reads it.

    Always query in the `User.objects.filter(oidc_identity__subject=...)`
    direction. The reverse accessor `user.oidc_identity` raises
    `RelatedObjectDoesNotExist` for a break-glass account that has no row, so
    nothing should dereference it without a reason to believe it exists.

    One realm-configuration dependency worth stating, because it would be
    invisible until it happened: OIDC only guarantees `sub` is stable for a
    given issuer *and client*. A realm switched to pairwise subject
    identifiers, or a deployment pointed at a different client id, invalidates
    every row here at once — and because these rows are what
    `filter_users_by_claims` matches on, the visible symptom is that every
    user silently gets a brand-new account with an empty request history
    rather than an error. `devauth` advertises `subject_types_supported:
    ['public']` for the same reason.
    """

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='oidc_identity'
    )
    #: Keycloak issues a UUID; 255 is room for any conformant `sub`.
    subject = models.CharField(max_length=255, unique=True)

    class Meta:
        verbose_name_plural = 'OIDC identities'

    def __str__(self) -> str:
        return f'{self.user_id} → {self.subject}'
