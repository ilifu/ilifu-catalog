"""Pure mapping from an OIDC claims dict to identity and an admin decision.

This module has no Django imports, no settings lookups and no database
access — it is a plain function of its input. That is what lets it sit
under the project's 100%-coverage gate and be exhaustively tested with bare
dicts, and it is deliberate: getting this wrong is the highest-risk mistake
in the whole auth surface. Too strict locks every admin out; too loose lets
anyone in. Neither failure is loud — both look, from the outside, like the
application working normally for everyone who isn't affected.

## The claim shape this is built against

The ilifu realm sends exactly these claims:

    sub, email_verified, name, preferred_username, given_name, family_name, email

Note what is *absent*: there is no `groups` claim and no `realm_access`
claim. An earlier version of this module read group membership out of both
of those shapes to decide admin, which against this realm could never have
granted anyone anything. Admin now comes from `ILIFU_ADMIN_EMAILS`, an
operator-configured allow-list of addresses, passed in by the caller.

## The email is used and then dropped

`MappedIdentity` has no `email` field, and that absence is the point rather
than an omission. The address is needed for exactly one decision — is this
person an admin — and that decision is made *here*, so the caller receives a
boolean and never sees the address at all. Nothing downstream can persist
what it was never given. The app stores no email anywhere: not on the user,
not in a hash, not in a log line.

For the same reason, neither `username` nor the two name fields may ever
fall back to the email. They are all stored on the user and rendered in the
page header, so an email in any of those chains would put the address back
in the database and on every screen. The `test_should_never_put_the_email_in
_a_stored_field` sweep exists to keep that true for every combination of
present and absent claims, because it was previously false: the old
display-name chain ended `... or email or subject`.

One honest limit on that guarantee: `given_name`/`family_name` (and
`preferred_username`) are user-editable in the same Keycloak account console
the `email_verified` rule exists for, so a person who types their address
into their own name fields will see it stored and rendered. That is their
input being displayed, not the email claim being persisted — the invariant
this module enforces is that the address the IdP asserts never lands in a
stored field, not that no stored string can look like one.

## Matching rule: exact equality after normalising both sides

Both the claim and every allow-list entry are stripped and case-folded, and
then compared for *exact equality*. Nothing else matches: no `+tag`
stripping, no dot-folding, no domain wildcards. `@ilifu.ac.za` as an entry
must not grant admin to everyone at the institution, and `riya` must not
grant it to `riya@example.ac.za`.

The asymmetry in consequences is what decides this, as it did for the group
rule before it: an admin locked out by a typo reports it the same day and it
is fixed in one line; a widened match that silently grants admin to the
wrong person is not something anyone notices until it matters.

An empty string never matches on either side. That guard is load-bearing:
`ILIFU_ADMIN_EMAILS=someone@example.ac.za,,` yields an empty entry, a claims
dict with no email normalises to the same empty string, and `'' == ''` would
otherwise promote every user in the realm.

## Why `email_verified` is required

An email allow-list is a materially more dangerous shape than the group
claim it replaced, and this is the reason. A group claim is asserted by the
identity provider and a user cannot edit it. An email address, if the realm
offers the self-service account console or self-registration, *is*
user-controlled input — so an unverified match would let any authenticated
user promote themselves by typing an allow-listed address into their own
profile.

So admin is granted only when `email_verified` is the boolean `True`,
checked by identity rather than truthiness: the string `'true'` and the
integer `1` are both refused, because a claim that arrived in the wrong
shape is not evidence of anything. The residual risk is the opposite
failure — a realm that stops emitting the claim locks every admin out — and
that one is loud, logged here by name, and fixed in Keycloak.

## Failing closed

Anything shaped unexpectedly — an `email` that isn't a string, a claims dict
that isn't a mapping, names that arrive as integers — is treated as *no
match* and *no value*, never as an error and never as a bypass. A hostile or
malformed claims dict denies admin; it never raises (except
`subject_from_claims`' `ClaimsError`, which is about identity, not
authorisation) and never grants.

`ADMIN_GROUP_NAME` used to live here. It names a Django `auth.Group` and has
nothing to do with claims, so it now lives in `accounts.permissions`, the
module that gates on it.
"""

from __future__ import annotations

import hashlib
import logging
import unicodedata
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

#: `django.contrib.auth.models.User.username`'s `max_length`.
USERNAME_MAX_LENGTH = 150

#: `User.first_name`/`last_name`'s `max_length`.
NAME_MAX_LENGTH = 150

#: Hex characters of the subject digest used to disambiguate a taken username.
_SHORT_DIGEST_LENGTH = 8

#: Hex characters of the subject digest used in the last-resort username.
_LONG_DIGEST_LENGTH = 32


class ClaimsError(ValueError):
    """Raised when a claims dict is missing what it needs to identify a user.

    This is distinct from an admin-decision "no match" — most users are not
    admins, and that is not an error. `ClaimsError` is reserved for the one
    claim a login cannot proceed at all without: the OIDC subject (`sub`).
    """


@dataclass(frozen=True, slots=True)
class MappedIdentity:
    """Who this login is, and whether they are an admin.

    Deliberately carries no `email` field — see the module docstring. The
    three string fields map onto stock `auth.User` columns: `username`,
    `first_name` and `last_name`, each already truncated to fit.

    `username_from_claim` records whether `username` was supplied by the
    `preferred_username` claim or invented from the subject. The fallback is
    right on create — an account needs *some* name — but an update must not
    replay it: a realm that stops mapping the claim does not error, it just
    sends fewer claims, and overwriting on that evidence would rewrite an
    established username to the raw UUID with nothing detecting it.
    """

    subject: str
    username: str
    username_from_claim: bool
    given_name: str
    family_name: str
    is_admin: bool


def subject_from_claims(claims: Mapping[str, Any]) -> str:
    """Return the OIDC `sub`, or raise `ClaimsError`.

    `sub` is the one claim OIDC guarantees is stable and unique per
    issuer/client pair, and is what a caller must match existing users on.
    It is deliberately never the email: see `accounts.backends` for why
    matching on a reassignable address is an account-takeover risk.

    Public because `verify_claims` needs to reject an unidentifiable login
    without being handed an allow-list it has no business seeing.
    """
    if not isinstance(claims, Mapping):
        raise ClaimsError(f'claims must be a mapping, got {type(claims).__name__}')
    subject = claims.get('sub')
    if not isinstance(subject, str) or not subject:
        raise ClaimsError("claims are missing a usable 'sub' (subject) claim")
    return subject


def normalise_email(value: Any) -> str:
    """Strip and lowercase an address for comparison; `''` for anything unusable.

    `lower` rather than `casefold`, and the distinction is a security edge
    rather than pedantry: `casefold` is a *compatibility* fold, so it also
    maps the ligature `ﬁ` onto `fi` and `ẞ` onto `ss` — meaning a verified
    mailbox at a visually-identical non-ASCII address would satisfy an
    ASCII allow-list entry. The module rule is exact equality after case
    normalisation and nothing else matches; for the ASCII addresses a
    `.env` file actually holds, `lower` is that rule and `casefold` is
    quietly more.
    """
    if not isinstance(value, str):
        return ''
    return value.strip().lower()


def is_admin_email(claims: Mapping[str, Any], admin_emails: Collection[str]) -> bool:
    """Decide admin status from the email claim and `admin_emails`.

    See the module docstring for the rule, the empty-string guard and why
    `email_verified` is required.
    """
    if not isinstance(claims, Mapping):
        return False

    email = normalise_email(claims.get('email'))
    # Never match on an empty address. This is what stops an empty
    # allow-list entry meeting an emailless claim and promoting everyone.
    if not email:
        return False
    if email not in {normalise_email(entry) for entry in admin_emails}:
        return False

    if claims.get('email_verified') is not True:
        # The one branch worth a log line: the operator listed this person
        # and it did not take effect. Without it, "I'm in ILIFU_ADMIN_EMAILS
        # and still not an admin" is indistinguishable from a typo or a
        # stale deploy. The subject identifies them; the address is not
        # logged, because logs are storage too and they leave the host.
        logger.warning(
            'refusing admin: an allow-listed address arrived unverified (sub=%s)',
            claims.get('sub'),
        )
        return False

    return True


def resolve_identity(claims: Mapping[str, Any], *, admin_emails: Collection[str]) -> MappedIdentity:
    """Map `claims` to a `MappedIdentity`, or raise `ClaimsError`.

    `admin_emails` is a required keyword argument with no default on
    purpose. A default of `()` would make every user silently a non-admin —
    the "too strict, and quiet about it" half of the failure this module
    exists to prevent. A caller that forgets gets a `TypeError`.
    """
    subject = subject_from_claims(claims)
    claimed_username = _as_text(claims.get('preferred_username'))
    given_name, family_name = _split_names(claims)
    return MappedIdentity(
        subject=subject,
        # NFKC, matching `UserManager.normalize_username`: Django applies it
        # on create but not on `update_user`'s plain save, so unless the
        # username is normalised here the collision pre-check can clear a
        # candidate the insert then folds onto an existing row.
        username=unicodedata.normalize('NFKC', claimed_username or subject)[:USERNAME_MAX_LENGTH],
        username_from_claim=bool(claimed_username),
        given_name=given_name[:NAME_MAX_LENGTH],
        family_name=family_name[:NAME_MAX_LENGTH],
        is_admin=is_admin_email(claims, admin_emails),
    )


def username_candidates(identity: MappedIdentity) -> tuple[str, ...]:
    """Usernames to try, in order, when the desired one may be taken.

    Deterministic — derived from the subject, never from a counter — so that
    a first login which fails half-way and is retried converges on the same
    name instead of accreting `-2`, `-3`, `-4`. A counter is also racy under
    two concurrent first logins.

    The last resort is `oidc-`-prefixed rather than name-shaped, so that a
    user who somehow reaches it is obviously an artefact of disambiguation
    and not a person called that.
    """
    digest = hashlib.sha256(identity.subject.encode('utf-8')).hexdigest()
    stem_length = USERNAME_MAX_LENGTH - _SHORT_DIGEST_LENGTH - 1
    ordered = (
        identity.username,
        f'{identity.username[:stem_length]}-{digest[:_SHORT_DIGEST_LENGTH]}',
        f'oidc-{digest[:_LONG_DIGEST_LENGTH]}',
    )
    # dict preserves insertion order and drops repeats — a name that is
    # already its own last resort must not be offered twice.
    return tuple(dict.fromkeys(ordered))


def _as_text(value: Any) -> str:
    """A stripped string, or `''` for anything that isn't usable text."""
    return value.strip() if isinstance(value, str) else ''


def _split_names(claims: Mapping[str, Any]) -> tuple[str, str]:
    """`(given, family)` from the split claims, falling back to `name`.

    Each part falls back independently, so a realm that sends `given_name`
    and `name` but no `family_name` still yields a surname. `name` is split
    on the *first* space only: `Jan van der Merwe` is one given name and a
    three-word family name, not four names.
    """
    given = _as_text(claims.get('given_name'))
    family = _as_text(claims.get('family_name'))
    if given and family:
        return given, family
    first, _, rest = _as_text(claims.get('name')).partition(' ')
    return given or first, family or rest.strip()
