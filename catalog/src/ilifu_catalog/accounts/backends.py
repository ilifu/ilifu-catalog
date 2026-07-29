"""OIDC authentication backend wiring `claims.py` to user creation/update.

`IlifuOIDCAuthenticationBackend` is the one place in this app that reaches
into settings and the database on the strength of claims — everything it
does not have to decide for itself (identity, admin-ness) is delegated to
the pure `claims.resolve_identity`, so this module stays a thin adapter
rather than a second place those rules could quietly drift.
"""

from __future__ import annotations

import logging
from typing import Any

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AbstractUser, Group
from django.db.models import QuerySet
from mozilla_django_oidc.auth import OIDCAuthenticationBackend  # type: ignore[import-untyped]

from ilifu_catalog.accounts.claims import ADMIN_GROUP_NAME, ClaimsError, resolve_identity

logger = logging.getLogger(__name__)


class IlifuOIDCAuthenticationBackend(OIDCAuthenticationBackend):  # type: ignore[misc]
    """Matches, creates and updates users from OIDC claims.

    Users are matched and created by ``username = claims['sub']`` (the OIDC
    subject), never by email. mozilla-django-oidc's own default backend
    matches on email, which is convenient but has a real account-takeover
    shape: identity providers can and do reassign or reissue email
    addresses (a person leaves, the address is recycled for someone else;
    a typo'd address is corrected), and matching on it would silently hand
    the previous owner's account — and everything requested under it — to
    whoever holds the address next. `sub` is the one claim OIDC guarantees
    is stable and unique for a given issuer/client pair, so it is used as
    the durable key instead; email is kept in sync as a display/contact
    field only.
    """

    def verify_claims(self, claims: dict[str, Any]) -> bool:
        """Reject a login outright if the claims can't even identify a user.

        This runs before `filter_users_by_claims`/`create_user`, so a claims
        payload missing `sub` fails the login cleanly here rather than
        raising out of `get_or_create_user` — `mozilla_django_oidc` treats a
        falsy `verify_claims` result as an ordinary failed login, not a
        crash.
        """
        try:
            resolve_identity(claims)
        except ClaimsError:
            logger.warning('rejecting OIDC login: claims did not resolve to an identity')
            return False
        return True

    def filter_users_by_claims(self, claims: dict[str, Any]) -> QuerySet[AbstractUser]:
        # `get_user_model()` rather than the base class's `self.UserModel`:
        # the base class comes from an untyped third-party package, so
        # every attribute on it — including `self.UserModel` — is `Any` to
        # mypy, which would make this method's declared return type a lie.
        identity = resolve_identity(claims)
        return get_user_model().objects.filter(username=identity.subject)

    def create_user(self, claims: dict[str, Any]) -> AbstractUser:
        identity = resolve_identity(claims)
        user = get_user_model().objects.create_user(
            username=identity.subject,
            email=identity.email,
            first_name=identity.display_name[:150],
        )
        self._sync_admin_group(user, identity.is_admin)
        return user

    def update_user(self, user: AbstractUser, claims: dict[str, Any]) -> AbstractUser:
        identity = resolve_identity(claims)
        user.email = identity.email
        user.first_name = identity.display_name[:150]
        user.save(update_fields=['email', 'first_name'])
        self._sync_admin_group(user, identity.is_admin)
        return user

    @staticmethod
    def _sync_admin_group(user: AbstractUser, is_admin: bool) -> None:
        """Add or remove `user` from the `ilifu-software-admin` Django group.

        Re-run on *every* login, not just at account creation, so that a
        group change made in Keycloak — granted or revoked — takes effect
        the next time the person signs in. Only ever accreting the group
        (never removing it) would mean the application admin gate outlives
        the Keycloak group membership that is supposed to control it.
        """
        admin_group, _ = Group.objects.get_or_create(name=ADMIN_GROUP_NAME)
        if is_admin:
            user.groups.add(admin_group)
        else:
            user.groups.remove(admin_group)
