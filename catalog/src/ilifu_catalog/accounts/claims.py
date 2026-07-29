"""Pure mapping from an OIDC claims dict to identity and an admin decision.

This module has no Django imports, no settings lookups and no database
access — it is a plain function of its input. That is what lets it sit
under the project's 100%-coverage gate and be exhaustively tested with bare
dicts, and it is deliberate: getting this wrong is the highest-risk mistake
in the whole auth surface. Too strict locks every admin out; too loose lets
anyone in. Neither failure is loud — both look, from the outside, like the
application working normally for everyone who isn't affected.

## Claim shapes handled

Keycloak can be configured to emit group/role membership two different
ways, and nothing guarantees ilifu's realm only ever uses one of them, so
both are read here and either can grant admin:

- a top-level ``"groups"`` claim: a flat list of group *paths*, each
  optionally prefixed with a single leading ``"/"`` for a top-level group,
  e.g. ``["/ilifu-software-admin", "/some-other-group"]``.
- realm roles nested under ``"realm_access"``: ``{"roles": [...]}`` — a flat
  list of role-name strings, conventionally with no leading slash at all.

## Matching rule: exact, case-sensitive, after stripping one leading slash

A candidate value grants admin only if, after stripping at most one leading
``"/"``, it is *exactly equal* to `ADMIN_GROUP_NAME`.

This is deliberately not a prefix or substring match. Keycloak groups are
commonly organised as parent/child hierarchies, and it is entirely plausible
for someone to later create ``ilifu-software-admin-readonly`` as a sibling,
or nest a ``/ilifu-software-admin/trainees`` subgroup under the real one —
a prefix match would silently promote every member of either to full admin.
Only a single leading slash is stripped (Keycloak's marker for a top-level
group), not the interior of a path: `/parent/ilifu-software-admin` is a
*different, more specific* group than `/ilifu-software-admin` and must not
match, or a nested group with the right name in the wrong place would grant
admin.

Case is not folded either. Keycloak role/group names are case-sensitive
identifiers on the IdP side, and folding case here would make a
differently-named group — created by a typo, or belonging to an unrelated
part of the realm — just as good as the real one. The asymmetry in
consequences is what decides this: a legitimate admin locked out by a case
mismatch is a same-day fix in Keycloak once reported; a case-insensitive
match silently granting admin to the wrong group is not something anyone
would notice until it mattered.

## Failing closed

Anything shaped unexpectedly — ``"groups"`` that isn't a list, elements
that aren't strings, ``"realm_access"`` that isn't a dict, a claims dict
that isn't even a mapping — is treated as *no match*, never as an error and
never as a bypass. A hostile or malformed claims dict denies admin; it never
raises (except `resolve_identity`'s `ClaimsError`, which is about identity,
not the admin decision — see below) and never grants.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

#: The Keycloak group/role name that gates admin access, ilifu-wide.
ADMIN_GROUP_NAME = 'ilifu-software-admin'


class ClaimsError(ValueError):
    """Raised when a claims dict is missing what it needs to identify a user.

    This is distinct from an admin-decision "no match" — most users are not
    admins, and that is not an error. `ClaimsError` is reserved for the one
    claim a login cannot proceed at all without: the OIDC subject (`sub`).
    """


@dataclass(frozen=True, slots=True)
class MappedIdentity:
    """The result of mapping a claims dict: who this is, and whether they are an admin."""

    subject: str
    email: str
    display_name: str
    is_admin: bool


def resolve_identity(claims: Mapping[str, Any]) -> MappedIdentity:
    """Map `claims` to a `MappedIdentity`, or raise `ClaimsError`.

    `subject` is read from `sub` — the one claim OIDC guarantees is stable
    and unique per issuer/client pair — and is what a caller should match
    existing users on. It is deliberately never `email`: see
    `accounts.backends` for why matching on email is an account-takeover
    risk that matching on `sub` avoids.
    """
    subject = _require_subject(claims)
    email = _as_str(claims.get('email')) or ''
    display_name = (
        _as_str(claims.get('name')) or _as_str(claims.get('preferred_username')) or email or subject
    )
    return MappedIdentity(
        subject=subject,
        email=email,
        display_name=display_name,
        is_admin=is_admin_claims(claims),
    )


def is_admin_claims(claims: Mapping[str, Any]) -> bool:
    """Decide admin status from `claims` alone. See the module docstring for the rule."""
    if not isinstance(claims, Mapping):
        return False
    return any(
        _normalise_group(candidate) == ADMIN_GROUP_NAME for candidate in _group_candidates(claims)
    )


def _require_subject(claims: Mapping[str, Any]) -> str:
    if not isinstance(claims, Mapping):
        raise ClaimsError(f'claims must be a mapping, got {type(claims).__name__}')
    subject = claims.get('sub')
    if not isinstance(subject, str) or not subject:
        raise ClaimsError("claims are missing a usable 'sub' (subject) claim")
    return subject


def _as_str(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def _group_candidates(claims: Mapping[str, Any]) -> list[str]:
    """Every string that could name a group/role, from either claim shape.

    Anything not shaped as expected is silently dropped rather than raising
    — see the module docstring's "failing closed" section.
    """
    candidates: list[str] = []

    groups = claims.get('groups')
    if isinstance(groups, list):
        candidates.extend(item for item in groups if isinstance(item, str))

    realm_access = claims.get('realm_access')
    if isinstance(realm_access, Mapping):
        roles = realm_access.get('roles')
        if isinstance(roles, list):
            candidates.extend(item for item in roles if isinstance(item, str))

    return candidates


def _normalise_group(raw: str) -> str:
    """Strip at most one leading '/' — Keycloak's top-level-group path marker."""
    return raw[1:] if raw.startswith('/') else raw
