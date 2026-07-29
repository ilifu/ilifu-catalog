"""Fixture identities devauth can mint tokens for.

Two users, matching the one boundary this whole app cares about: one with
no special group membership, and one in `ilifu-software-admin`. The admin
user carries the admin marker in *both* claim shapes `accounts.claims`
reads (`groups` and `realm_access.roles`) — logging in as them exercises
both code paths, not just whichever one a real Keycloak realm happens to be
configured with.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ilifu_catalog.accounts.claims import ADMIN_GROUP_NAME


@dataclass(frozen=True, slots=True)
class DevUser:
    """A fixture identity: the picker's option value doubles as the `sub` claim."""

    key: str
    label: str
    email: str
    name: str
    groups: tuple[str, ...] = ()
    realm_roles: tuple[str, ...] = ()

    def claims(self) -> dict[str, Any]:
        """The claim set devauth issues for this user — same shape real Keycloak uses."""
        return {
            'sub': self.key,
            'email': self.email,
            'name': self.name,
            'preferred_username': self.email.split('@')[0],
            'groups': list(self.groups),
            'realm_access': {'roles': list(self.realm_roles)},
        }


PLAIN_USER = DevUser(
    key='dev-plain-user',
    label='Asha Naidoo — researcher, no admin group',
    email='asha.naidoo@example.ac.za',
    name='Asha Naidoo',
    groups=('/ilifu-users',),
    realm_roles=('offline_access', 'uma_authorization'),
)

ADMIN_USER = DevUser(
    key='dev-admin-user',
    label='Werner Groenewald — ilifu-software-admin',
    email='werner.groenewald@example.ac.za',
    name='Werner Groenewald',
    groups=('/ilifu-users', f'/{ADMIN_GROUP_NAME}'),
    realm_roles=('offline_access', 'uma_authorization', ADMIN_GROUP_NAME),
)

FIXTURE_USERS: tuple[DevUser, ...] = (PLAIN_USER, ADMIN_USER)


def find_fixture_user(key: str) -> DevUser | None:
    """The fixture user named `key`, or `None` if it doesn't match one we ship."""
    return next((user for user in FIXTURE_USERS if user.key == key), None)
