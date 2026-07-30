"""Fixture identities devauth can mint tokens for.

The claim set below is the *real ilifu realm's shape*, key for key:

    sub, email_verified, name, preferred_username, given_name, family_name, email

That matters more than it looks. A fake issuer whose claims are richer than
the real one turns every "what if this claim is missing" question into an
untested branch — and this file used to emit `groups` and `realm_access`
claims that the real realm does not send at all, which is how a whole
group-membership admin path survived here while being dead in production.

Three users, spanning the boundaries the app actually decides on:

- a plain researcher, whose address is not on the allow-list;
- an admin, whose address is;
- an *unverified* user whose address is also on the allow-list, and who must
  therefore still be refused admin. That last one exists because the
  `email_verified` requirement in `accounts.claims` is the only thing
  standing between a self-service email change and self-promotion, and a
  guard with no way to exercise it end to end is a guard nobody trusts.

Note that admin-ness is no longer a property of a fixture: it depends on
`settings.ILIFU_ADMIN_EMAILS`, whose development default is
`ADMIN_USER.email`. `catalog/tests/test_settings.py` keeps the two in step.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class DevUser:
    """A fixture identity: the picker's option value doubles as the `sub` claim."""

    key: str
    label: str
    email: str
    given_name: str
    family_name: str
    username: str
    email_verified: bool = True

    @property
    def name(self) -> str:
        """The `name` claim: Keycloak sends it alongside the split parts."""
        return f'{self.given_name} {self.family_name}'

    def claims(self) -> dict[str, Any]:
        """The claim set devauth issues — the real realm's keys, exactly.

        `email_verified` is omitted rather than set to `False` for the
        unverified fixture, because an absent claim is what a realm that does
        not populate it actually sends, and that is the case worth being able
        to reproduce by hand.
        """
        claims: dict[str, Any] = {
            'sub': self.key,
            'name': self.name,
            'preferred_username': self.username,
            'given_name': self.given_name,
            'family_name': self.family_name,
            'email': self.email,
        }
        if self.email_verified:
            claims['email_verified'] = True
        return claims


PLAIN_USER = DevUser(
    key='dev-plain-user',
    label='Asha Naidoo — researcher, not on the admin allow-list',
    email='asha.naidoo@example.ac.za',
    given_name='Asha',
    family_name='Naidoo',
    username='asha',
)

ADMIN_USER = DevUser(
    key='dev-admin-user',
    label='Werner Groenewald — admin via ILIFU_ADMIN_EMAILS',
    email='werner.groenewald@example.ac.za',
    given_name='Werner',
    family_name='Groenewald',
    username='werner',
)

UNVERIFIED_ADMIN_USER = DevUser(
    key='dev-unverified-admin-user',
    label='Werner Groenewald (unverified email) — allow-listed, still refused',
    # Deliberately the same address as ADMIN_USER, under a different subject:
    # this is precisely the self-promotion attempt the `email_verified`
    # requirement exists to refuse, and signing in as this fixture must not
    # reach the admin screen.
    email='werner.groenewald@example.ac.za',
    given_name='Werner',
    family_name='Groenewald',
    username='werner.unverified',
    email_verified=False,
)

FIXTURE_USERS: tuple[DevUser, ...] = (PLAIN_USER, ADMIN_USER, UNVERIFIED_ADMIN_USER)


def find_fixture_user(key: str) -> DevUser | None:
    """The fixture user named `key`, or `None` if it doesn't match one we ship."""
    return next((user for user in FIXTURE_USERS if user.key == key), None)
