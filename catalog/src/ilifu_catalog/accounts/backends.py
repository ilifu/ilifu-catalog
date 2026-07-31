"""OIDC authentication backend wiring `claims.py` to user creation/update.

`IlifuOIDCAuthenticationBackend` is the one place in this app that reaches
into settings and the database on the strength of claims — everything it
does not have to decide for itself (identity, admin-ness) is delegated to
the pure `claims.resolve_identity`, so this module stays a thin adapter
rather than a second place those rules could quietly drift.
"""

from __future__ import annotations

import logging
from collections.abc import Collection, Mapping
from typing import Any

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AbstractUser, Group
from django.core.exceptions import SuspiciousOperation
from django.db import IntegrityError, transaction
from django.db.models import QuerySet
from mozilla_django_oidc.auth import OIDCAuthenticationBackend  # type: ignore[import-untyped]

from ilifu_catalog.accounts.claims import (
    ClaimsError,
    MappedIdentity,
    resolve_identity,
    subject_from_claims,
    username_candidates,
)
from ilifu_catalog.accounts.models import OIDCIdentity
from ilifu_catalog.accounts.permissions import ADMIN_GROUP_NAME

logger = logging.getLogger(__name__)


def _admin_emails() -> Collection[str]:
    """`settings.ILIFU_ADMIN_EMAILS`, read through `getattr` for django-stubs' sake.

    See `software.views_catalog._support_email`'s docstring for why the ignore
    is narrowed to a single accessor rather than repeated at every call site:
    django-stubs types `django.conf.settings` against Django's own
    `global_settings`, and this project's settings modules build their
    namespace with `globals().update(...)`, so any project-defined setting is
    an error to mypy however real it is.
    """
    return list(settings.ILIFU_ADMIN_EMAILS)  # type: ignore[misc]


class IlifuOIDCAuthenticationBackend(OIDCAuthenticationBackend):  # type: ignore[misc]
    """Matches, creates and updates users from OIDC claims.

    Users are matched and created by the OIDC subject (`claims['sub']`), held
    in its own `accounts.OIDCIdentity` row — never by email, and no longer by
    username either.

    Not by email, because mozilla-django-oidc's own default backend matches on
    it and that has a real account-takeover shape: identity providers can and
    do reassign or reissue addresses (a person leaves and the address is
    recycled; a typo is corrected), so matching on it would silently hand the
    previous owner's account, and everything requested under it, to whoever
    holds the address next. This app does not even store the address — see
    `accounts.claims`.

    Not by username, because `User.username` now holds Keycloak's
    `preferred_username`, which is mutable and in principle reassignable for
    exactly the same reasons. `sub` is the one claim OIDC guarantees is stable
    and unique for a given issuer/client pair, so it is the durable key and
    the username is free to be merely what people are called.

    Admin membership comes from `settings.ILIFU_ADMIN_EMAILS` and is
    re-derived on *every* login, so a change to that list takes effect at the
    person's next sign-in. Note what that does not cover: a live session. See
    `accounts.management.commands.revoke_software_admins`.
    """

    def verify_claims(self, claims: dict[str, Any]) -> bool:
        """Reject a login outright if the claims can't even identify a user.

        This runs before `filter_users_by_claims`/`create_user`, so a claims
        payload missing `sub` fails the login cleanly here rather than
        raising out of `get_or_create_user` — `mozilla_django_oidc` treats a
        falsy `verify_claims` result as an ordinary failed login, not a
        crash.

        Overriding it is also what keeps an emailless login *working*:
        mozilla's own implementation refuses one whenever `email` appears in
        `OIDC_RP_SCOPES`, and a user without an email address should still be
        able to sign in — they simply cannot be an admin.
        """
        try:
            subject_from_claims(claims)
        except ClaimsError:
            logger.warning('rejecting OIDC login: claims did not resolve to an identity')
            return False
        return True

    def describe_user_by_claims(self, claims: dict[str, Any]) -> str:
        """Identify a login in log output by subject, never by email address.

        mozilla's own implementation returns `'email {}'.format(...)` and it
        is logged verbatim on the duplicate-user path. Logs are storage too,
        and they leave the host — so this app's rule is that a log line
        carries the `sub`.
        """
        subject = claims.get('sub') if isinstance(claims, Mapping) else None
        return f'sub {subject}'

    def filter_users_by_claims(self, claims: dict[str, Any]) -> QuerySet[AbstractUser]:
        # `get_user_model()` rather than the base class's `self.UserModel`:
        # the base class comes from an untyped third-party package, so
        # every attribute on it — including `self.UserModel` — is `Any` to
        # mypy, which would make this method's declared return type a lie.
        subject = subject_from_claims(claims)
        return get_user_model().objects.filter(oidc_identity__subject=subject)

    def create_user(self, claims: dict[str, Any]) -> AbstractUser:
        """Create the user, their identity row and their group, or none of them.

        The `atomic()` block is load-bearing rather than hygiene. A `User`
        with no `OIDCIdentity` is invisible to `filter_users_by_claims`, so
        the *next* login would take this branch again — and rather than
        failing loudly on the username's unique constraint the way it used to,
        it would now quietly disambiguate to `jeremy-3f9a1c2b` and hand the
        person a second, empty account. Silent per-login account duplication
        is a far worse failure than a refused login, and only the transaction
        prevents it.

        Note that `UserProfile` is created inside this block too: the
        `post_save` receiver in `accounts.apps` runs synchronously, inside
        `create_user()`. That dependency stops holding the moment someone
        converts the receiver to `transaction.on_commit` or a Celery task.
        """
        identity = self._identity(claims)
        try:
            with transaction.atomic():
                user = get_user_model().objects.create_user(
                    username=self._available_username(identity, exclude_pk=None),
                    first_name=identity.given_name,
                    last_name=identity.family_name,
                )
                OIDCIdentity.objects.create(user=user, subject=identity.subject)
                self._sync_admin_group(user, identity.is_admin)
        except IntegrityError as error:
            # Caught *outside* the atomic block on purpose: catching inside a
            # non-savepointed atomic block leaves the transaction unusable for
            # anything that follows. `SuspiciousOperation` is what
            # `OIDCAuthenticationBackend.authenticate` turns into an ordinary
            # failed login rather than a 500.
            logger.warning('OIDC user creation failed for sub=%s', identity.subject)
            raise SuspiciousOperation('could not create a user for these claims') from error
        return user

    def update_user(self, user: AbstractUser, claims: dict[str, Any]) -> AbstractUser:
        """Refresh the stored name and username, and re-derive admin membership.

        The username is refreshed as well as the names, so a rename in
        Keycloak shows up here. That is safe because nothing keys on it:
        `SoftwareRequest.user` is a foreign key by primary key, the session
        stores the primary key, and `get_session_auth_hash()` derives from the
        password — so a rename does not orphan a request or sign anyone out.

        A refresh only happens on positive evidence, though. An absent claim
        is not a rename: a realm that stops mapping `preferred_username` or
        stops granting `profile` does not error, it just sends fewer claims —
        and acting on that would rewrite an established username to the raw
        subject UUID and blank both names, silently, on the next login. So an
        invented username (`username_from_claim` is `False`) keeps the stored
        one, and each name field is only overwritten when its claim arrived
        non-empty. The cost is that a name genuinely *cleared* in Keycloak
        outlives the clearing here; a rename still propagates.

        The `IntegrityError` guard mirrors `create_user`'s, for the same
        reason and with the same shape. `_available_username` checks and then
        saves, so a name freed by a third person's rename can be found free by
        two logins at once; the loser hits the unique constraint. That is a
        refused login, not a 500, and the transaction is what leaves them
        their previous username rather than half a rename.
        """
        identity = self._identity(claims)
        try:
            with transaction.atomic():
                if identity.username_from_claim:
                    user.username = self._available_username(
                        identity, exclude_pk=user.pk, current_username=user.username
                    )
                if identity.given_name:
                    user.first_name = identity.given_name
                if identity.family_name:
                    user.last_name = identity.family_name
                user.save(update_fields=['username', 'first_name', 'last_name'])
                self._sync_admin_group(user, identity.is_admin)
        except IntegrityError as error:
            # Caught outside the atomic block, for the reason `create_user`
            # spells out. `refresh_from_db` because the in-memory `user` still
            # carries the name that failed to save, and it is the object the
            # caller — and any later handler in the same request — goes on
            # holding.
            user.refresh_from_db()
            logger.warning('OIDC user update failed for sub=%s', identity.subject)
            raise SuspiciousOperation('could not update the user for these claims') from error
        return user

    @staticmethod
    def _identity(claims: dict[str, Any]) -> MappedIdentity:
        return resolve_identity(claims, admin_emails=_admin_emails())

    @classmethod
    def _available_username(
        cls, identity: MappedIdentity, *, exclude_pk: Any, current_username: str | None = None
    ) -> str:
        """The first of `username_candidates` no *other* user holds.

        `iexact` rather than `exact`: Django's unique constraint is
        case-sensitive, so `A.Smith` and `a.smith` can legally coexist, and
        two accounts that render identically in the page header and the admin
        request queue are worse than a disambiguated name. The extra cost is
        one unindexed comparison per login, on a table with a few hundred
        rows.

        `exclude_pk` is the primary key to ignore, which differs by caller and
        is the crux of both behaviours worth having:

        - On create it is `None`, so nothing is ignored. That is what protects
          a break-glass `createsuperuser` account: a Keycloak user whose
          `preferred_username` happens to be `dane` gets `dane-3f9a1c2b` and
          can never resolve onto, or rename, the local account.
        - On update it is the user's own key, so an unchanged name is
          trivially kept and a case-only change in Keycloak renames in place
          instead of colliding with itself.

        `current_username` is what the caller's user is already called, so a
        disambiguation is only *warned* about when it produces a name the
        account does not already hold. Without it, every later login of a
        disambiguated account re-reported the same collision — one warning
        per login for the life of the account, plus an incumbent query each
        time — burying the line that meant something under copies that mean
        nothing.
        """
        others = get_user_model().objects.all()
        if exclude_pk is not None:
            others = others.exclude(pk=exclude_pk)
        for candidate in username_candidates(identity):
            if not others.filter(username__iexact=candidate).exists():
                if candidate != identity.username and candidate != current_username:
                    cls._warn_about_a_taken_username(identity, others)
                return candidate
        raise SuspiciousOperation(
            f'every candidate username for sub={identity.subject} is already taken'
        )

    @staticmethod
    def _warn_about_a_taken_username(identity: MappedIdentity, others: QuerySet[Any]) -> None:
        """Report a username collision without resolving it by force.

        The interesting case is a genuine Keycloak reassignment: a person
        leaves, and their `preferred_username` is later given to someone else.
        The newcomer gets a disambiguated name while the departed account
        keeps the clean one, which looks wrong and is nevertheless correct —
        nothing in the claims says the IdP retired the old subject, and
        "rename the incumbent and take their name" is the first step of every
        account-takeover story this class exists to avoid.

        So it is logged, with both subjects and no email address, for an
        operator to resolve by hand.
        """
        incumbent = others.filter(username__iexact=identity.username).first()
        incumbent_identity = getattr(incumbent, 'oidc_identity', None)
        logger.warning(
            'username %r is already held by sub=%s, so sub=%s was given a '
            'disambiguated one; resolve by hand if the IdP reassigned it',
            identity.username,
            getattr(incumbent_identity, 'subject', 'a local account'),
            identity.subject,
        )

    @staticmethod
    def _sync_admin_group(user: AbstractUser, is_admin: bool) -> None:
        """Add or remove `user` from the `ilifu-software-admin` Django group.

        Re-run on *every* login, not just at account creation, so that a
        change to `ILIFU_ADMIN_EMAILS` — granted or revoked — takes effect
        the next time the person signs in. Only ever accreting the group
        (never removing it) would mean the application admin gate outlives
        the configuration that is supposed to control it.

        This is also the reason the app can gate on admin without storing
        anyone's email: the address decides the group at login, and only the
        group is persisted.
        """
        admin_group, _ = Group.objects.get_or_create(name=ADMIN_GROUP_NAME)
        if is_admin:
            user.groups.add(admin_group)
        else:
            user.groups.remove(admin_group)
