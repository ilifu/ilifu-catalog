"""Tests for `ilifu_catalog.accounts.claims` — the OIDC claims → identity mapping.

This module sits under the project's 100%-coverage gate and is the
highest-risk code in the auth surface: too strict locks admins out, too
loose lets anyone in. Every test below is written against that failure mode,
not against line coverage for its own sake — each one names a concrete claim
shape a real (or hostile) identity provider could plausibly send.

The admin decision is now an *email allow-list*, which is a materially more
dangerous shape than the group claim it replaced: a group claim is asserted
by the IdP, whereas an email address may be editable by the user it belongs
to. That is why `email_verified` is tested as thoroughly as the address
itself, and why the "no partial match" cases below are not padding.

No Django, no database: `claims.py` is a pure function of its input, so
every test here is a bare dict in, a value out.
"""

from __future__ import annotations

import logging
from typing import Any

import pytest

from ilifu_catalog.accounts.claims import (
    ClaimsError,
    MappedIdentity,
    is_admin_email,
    normalise_email,
    resolve_identity,
    subject_from_claims,
    username_candidates,
)

#: A claims dict shaped exactly like the ilifu realm's, with a fictional user.
REALM_CLAIMS: dict[str, Any] = {
    'sub': '82786d79-6f1c-4ade-b28f-a5931a160985',
    'email_verified': True,
    'name': 'Riya Patel',
    'preferred_username': 'riya',
    'given_name': 'Riya',
    'family_name': 'Patel',
    'email': 'riya@example.ac.za',
}

ADMINS = ('riya@example.ac.za',)
NO_ADMINS: tuple[str, ...] = ()


def claims_with(**overrides: Any) -> dict[str, Any]:
    """`REALM_CLAIMS` with keys replaced, or removed when the value is `None`."""
    merged = {**REALM_CLAIMS, **overrides}
    return {key: value for key, value in merged.items() if value is not None}


class TestSubjectFromClaims:
    """`sub` is the one claim a login cannot proceed without."""

    def test_should_return_the_subject_when_present(self) -> None:
        assert subject_from_claims({'sub': 'user-1'}) == 'user-1'

    def test_should_raise_claims_error_when_sub_is_missing_entirely(self) -> None:
        with pytest.raises(ClaimsError):
            subject_from_claims({'email': 'no-subject@example.ac.za'})

    def test_should_raise_claims_error_when_sub_is_an_empty_string(self) -> None:
        with pytest.raises(ClaimsError):
            subject_from_claims({'sub': ''})

    def test_should_raise_claims_error_when_sub_is_not_a_string(self) -> None:
        with pytest.raises(ClaimsError):
            subject_from_claims({'sub': 12345})

    def test_should_raise_claims_error_when_claims_is_not_a_mapping(self) -> None:
        with pytest.raises(ClaimsError):
            subject_from_claims(None)  # type: ignore[arg-type]

    def test_should_raise_claims_error_when_claims_is_a_bare_list(self) -> None:
        with pytest.raises(ClaimsError):
            subject_from_claims(['sub', 'user-1'])  # type: ignore[arg-type]


class TestNormaliseEmail:
    """One normalisation, applied identically to the claim and to the allow-list."""

    def test_should_lowercase_and_strip(self) -> None:
        assert normalise_email('  Riya@Example.AC.ZA  ') == 'riya@example.ac.za'

    def test_should_lowercase_rather_than_casefold(self) -> None:
        # `casefold` is a *compatibility* fold: it also maps the ligature
        # `ﬁ` onto `fi` and the sharp s onto `ss`, so a verified mailbox at
        # a visually-identical non-ASCII address would satisfy an ASCII
        # allow-list entry. That contradicts the module's documented rule —
        # exact equality after case normalisation, nothing else matches —
        # and the docstring's own asymmetry argument decides it: a locked-out
        # admin is loud, a widened match is silent.
        assert normalise_email('ﬁrst.admin@example.ac.za') != normalise_email(
            'first.admin@example.ac.za'
        )
        assert normalise_email('WEIẞ@example.ac.za') != normalise_email('weiss@example.ac.za')

    def test_should_return_empty_string_for_a_non_string(self) -> None:
        assert normalise_email(12345) == ''

    def test_should_return_empty_string_for_none(self) -> None:
        assert normalise_email(None) == ''

    def test_should_return_empty_string_for_whitespace_only(self) -> None:
        assert normalise_email('   ') == ''


class TestIsAdminEmail:
    """The whole authorisation decision. Every case here is a security boundary."""

    def test_should_grant_when_the_verified_email_is_on_the_list(self) -> None:
        assert is_admin_email(REALM_CLAIMS, ADMINS) is True

    def test_should_deny_when_the_email_is_not_on_the_list(self) -> None:
        assert is_admin_email(REALM_CLAIMS, ('someone.else@example.ac.za',)) is False

    def test_should_deny_when_the_list_is_empty(self) -> None:
        assert is_admin_email(REALM_CLAIMS, NO_ADMINS) is False

    def test_should_grant_when_the_claim_differs_only_in_case(self) -> None:
        claims = claims_with(email='RIYA@EXAMPLE.AC.ZA')
        assert is_admin_email(claims, ADMINS) is True

    def test_should_grant_when_the_list_entry_differs_only_in_case(self) -> None:
        assert is_admin_email(REALM_CLAIMS, ('Riya@Example.ac.za',)) is True

    def test_should_grant_when_either_side_carries_incidental_whitespace(self) -> None:
        claims = claims_with(email='  riya@example.ac.za ')
        assert is_admin_email(claims, (' riya@example.ac.za ',)) is True

    def test_should_deny_when_the_claims_carry_no_email_at_all(self) -> None:
        assert is_admin_email(claims_with(email=None), ADMINS) is False

    def test_should_deny_when_the_email_claim_is_not_a_string(self) -> None:
        assert is_admin_email(claims_with(email=12345), ADMINS) is False

    def test_should_deny_when_an_empty_list_entry_meets_an_emailless_claim(self) -> None:
        """The bug this prevents: `ILIFU_ADMIN_EMAILS=a@x,,` promoting everyone.

        An empty entry normalises to `''`, and so does a missing email claim.
        Without an explicit guard, `'' == ''` would make every user an admin.
        """
        assert is_admin_email(claims_with(email=None), ('', 'a@example.ac.za')) is False

    def test_should_deny_when_the_list_entry_names_only_a_domain(self) -> None:
        assert is_admin_email(REALM_CLAIMS, ('@example.ac.za',)) is False

    def test_should_deny_when_the_list_entry_is_a_prefix_of_the_claim(self) -> None:
        assert is_admin_email(REALM_CLAIMS, ('riya',)) is False

    def test_should_not_treat_a_plus_tag_as_the_same_address(self) -> None:
        claims = claims_with(email='riya+admin@example.ac.za')
        assert is_admin_email(claims, ADMINS) is False

    def test_should_deny_when_email_verified_is_absent(self) -> None:
        """An unverified address is user-controlled input, so it cannot grant.

        This is the difference between an allow-list and the group claim it
        replaced: if the realm lets people edit their own email, an
        unverified match would let any authenticated user self-promote.
        """
        assert is_admin_email(claims_with(email_verified=None), ADMINS) is False

    def test_should_deny_when_email_verified_is_false(self) -> None:
        assert is_admin_email(claims_with(email_verified=False), ADMINS) is False

    def test_should_deny_when_email_verified_is_the_string_true(self) -> None:
        """`is True`, not truthiness — a string is not a verified flag."""
        assert is_admin_email(claims_with(email_verified='true'), ADMINS) is False

    def test_should_deny_when_email_verified_is_one(self) -> None:
        assert is_admin_email(claims_with(email_verified=1), ADMINS) is False

    def test_should_deny_when_claims_is_not_a_mapping(self) -> None:
        assert is_admin_email(None, ADMINS) is False  # type: ignore[arg-type]

    def test_should_warn_when_an_allow_listed_address_arrives_unverified(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The one case that is worth a log line: the operator's intent failed.

        Without it, "I put myself in ILIFU_ADMIN_EMAILS and I'm still not an
        admin" is indistinguishable from a typo, a stale deploy, or a wrong
        realm.
        """
        with caplog.at_level(logging.WARNING):
            is_admin_email(claims_with(email_verified=False), ADMINS)

        assert len(caplog.records) == 1
        assert REALM_CLAIMS['sub'] in caplog.text

    def test_should_not_log_the_address_when_it_warns(self) -> None:
        """Logs are storage too, and they leave the host."""
        records: list[logging.LogRecord] = []
        handler = logging.Handler()
        handler.emit = records.append  # type: ignore[method-assign]
        logger = logging.getLogger('ilifu_catalog.accounts.claims')
        logger.addHandler(handler)
        try:
            is_admin_email(claims_with(email_verified=False), ADMINS)
        finally:
            logger.removeHandler(handler)

        assert records
        assert '@' not in ''.join(record.getMessage() for record in records)

    def test_should_not_warn_when_an_unverified_address_is_not_allow_listed(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.WARNING):
            is_admin_email(claims_with(email_verified=False), ('other@example.ac.za',))

        assert caplog.records == []


class TestResolveIdentity:
    """The full claims → `MappedIdentity` mapping."""

    def test_should_map_the_realm_claim_shape(self) -> None:
        identity = resolve_identity(REALM_CLAIMS, admin_emails=ADMINS)

        assert identity == MappedIdentity(
            subject='82786d79-6f1c-4ade-b28f-a5931a160985',
            username='riya',
            username_from_claim=True,
            given_name='Riya',
            family_name='Patel',
            is_admin=True,
        )

    def test_should_record_whether_the_username_came_from_a_claim(self) -> None:
        """`update_user` needs to know a username was invented, not claimed.

        The subject fallback is right on create — an account needs *some*
        name — but replaying it on update would rewrite an established
        username to the raw UUID the moment the `preferred_username` mapper
        is dropped or `profile` stops being granted.
        """
        from_claim = resolve_identity(REALM_CLAIMS, admin_emails=NO_ADMINS)
        invented = resolve_identity(claims_with(preferred_username=None), admin_emails=NO_ADMINS)

        assert from_claim.username_from_claim is True
        assert invented.username_from_claim is False

    def test_should_treat_a_whitespace_username_claim_as_absent(self) -> None:
        identity = resolve_identity(claims_with(preferred_username='   '), admin_emails=NO_ADMINS)

        assert identity.username_from_claim is False
        assert identity.username == claims_with()['sub']

    def test_should_normalise_the_username_to_nfkc_like_djangos_create_user(self) -> None:
        """The mapper must agree with `UserManager.normalize_username`.

        Django NFKC-normalises on *create* only; the update path saves the
        username as given. Unless the mapper normalises first, the collision
        pre-check can clear a candidate that the insert then normalises onto
        an existing row — a permanent refused login misread as a race — and
        an update can store a form create would have folded.
        """
        identity = resolve_identity(claims_with(preferred_username='ﬁona'), admin_emails=NO_ADMINS)

        assert identity.username == 'fiona'

    def test_should_require_admin_emails_as_a_keyword_argument(self) -> None:
        """No default: a caller that forgets must fail loudly, not silently deny."""
        with pytest.raises(TypeError):
            resolve_identity(REALM_CLAIMS)  # type: ignore[call-arg]

    def test_should_deny_admin_for_an_ordinary_user(self) -> None:
        identity = resolve_identity(REALM_CLAIMS, admin_emails=NO_ADMINS)

        assert identity.is_admin is False

    def test_should_never_expose_an_email_attribute(self) -> None:
        """Making the address unrepresentable beats merely not persisting it."""
        identity = resolve_identity(REALM_CLAIMS, admin_emails=ADMINS)

        assert not hasattr(identity, 'email')

    def test_mapped_identity_should_be_frozen(self) -> None:
        identity = resolve_identity(REALM_CLAIMS, admin_emails=NO_ADMINS)

        with pytest.raises(AttributeError):
            identity.subject = 'someone-else'  # type: ignore[misc]

    def test_should_raise_claims_error_when_sub_is_unusable(self) -> None:
        with pytest.raises(ClaimsError):
            resolve_identity(claims_with(sub=None), admin_emails=ADMINS)


class TestResolveIdentityUsername:
    """The username is displayed and stored. It must never be an address."""

    def test_should_take_preferred_username_when_present(self) -> None:
        identity = resolve_identity(REALM_CLAIMS, admin_emails=NO_ADMINS)

        assert identity.username == 'riya'

    def test_should_strip_surrounding_whitespace(self) -> None:
        claims = claims_with(preferred_username='  riya  ')

        assert resolve_identity(claims, admin_emails=NO_ADMINS).username == 'riya'

    def test_should_fall_back_to_the_subject_when_preferred_username_is_absent(self) -> None:
        claims = claims_with(preferred_username=None)

        assert resolve_identity(claims, admin_emails=NO_ADMINS).username == REALM_CLAIMS['sub']

    def test_should_fall_back_to_the_subject_when_preferred_username_is_blank(self) -> None:
        claims = claims_with(preferred_username='   ')

        assert resolve_identity(claims, admin_emails=NO_ADMINS).username == REALM_CLAIMS['sub']

    def test_should_fall_back_to_the_subject_when_preferred_username_is_not_a_string(self) -> None:
        claims = claims_with(preferred_username=12345)

        assert resolve_identity(claims, admin_emails=NO_ADMINS).username == REALM_CLAIMS['sub']

    def test_should_use_the_subject_not_the_email_when_only_an_email_is_present(self) -> None:
        """The regression this pins: an email-shaped username in `auth_user`."""
        claims = {'sub': 'user-1', 'email': 'riya@example.ac.za', 'email_verified': True}

        identity = resolve_identity(claims, admin_emails=ADMINS)

        assert identity.username == 'user-1'

    def test_should_truncate_the_username_to_the_model_field_length(self) -> None:
        claims = claims_with(preferred_username='r' * 200)

        assert len(resolve_identity(claims, admin_emails=NO_ADMINS).username) == 150


class TestResolveIdentityNames:
    """`given_name`/`family_name` → `first_name`/`last_name`, never the email."""

    def test_should_take_the_split_names_when_the_realm_supplies_them(self) -> None:
        identity = resolve_identity(REALM_CLAIMS, admin_emails=NO_ADMINS)

        assert (identity.given_name, identity.family_name) == ('Riya', 'Patel')

    def test_should_split_the_name_claim_when_the_parts_are_absent(self) -> None:
        claims = claims_with(given_name=None, family_name=None)

        identity = resolve_identity(claims, admin_emails=NO_ADMINS)

        assert (identity.given_name, identity.family_name) == ('Riya', 'Patel')

    def test_should_split_only_on_the_first_space(self) -> None:
        claims = claims_with(given_name=None, family_name=None, name='Jan van der Merwe')

        identity = resolve_identity(claims, admin_emails=NO_ADMINS)

        assert (identity.given_name, identity.family_name) == ('Jan', 'van der Merwe')

    def test_should_leave_the_family_name_empty_for_a_single_word_name(self) -> None:
        claims = claims_with(given_name=None, family_name=None, name='Riya')

        identity = resolve_identity(claims, admin_emails=NO_ADMINS)

        assert (identity.given_name, identity.family_name) == ('Riya', '')

    def test_should_fill_only_the_missing_part_from_the_name_claim(self) -> None:
        claims = claims_with(family_name=None)

        identity = resolve_identity(claims, admin_emails=NO_ADMINS)

        assert (identity.given_name, identity.family_name) == ('Riya', 'Patel')

    def test_should_leave_both_names_empty_when_no_name_claim_survives(self) -> None:
        claims = claims_with(given_name=None, family_name=None, name=None)

        identity = resolve_identity(claims, admin_emails=NO_ADMINS)

        assert (identity.given_name, identity.family_name) == ('', '')

    def test_should_ignore_non_string_name_claims(self) -> None:
        claims = claims_with(given_name=1, family_name=2, name=3)

        identity = resolve_identity(claims, admin_emails=NO_ADMINS)

        assert (identity.given_name, identity.family_name) == ('', '')

    def test_should_truncate_each_name_to_the_model_field_length(self) -> None:
        claims = claims_with(given_name='g' * 200, family_name='f' * 200)

        identity = resolve_identity(claims, admin_emails=NO_ADMINS)

        assert len(identity.given_name) == 150
        assert len(identity.family_name) == 150

    @pytest.mark.parametrize(
        'overrides',
        [
            {},
            {'given_name': None},
            {'family_name': None},
            {'given_name': None, 'family_name': None},
            {'given_name': None, 'family_name': None, 'name': None},
            {'name': None},
            {'preferred_username': None},
            {'given_name': None, 'family_name': None, 'name': None, 'preferred_username': None},
        ],
    )
    def test_should_never_put_the_email_in_a_stored_field(self, overrides: dict[str, Any]) -> None:
        """Swept across every combination, because one gap re-stores the address.

        The old display-name chain had `email` in it, so any claim shape
        missing both `name` and `preferred_username` persisted the address in
        `first_name` and rendered it in the page header.
        """
        identity = resolve_identity(claims_with(**overrides), admin_emails=ADMINS)

        assert '@' not in identity.given_name
        assert '@' not in identity.family_name
        assert '@' not in identity.username


class TestUsernameCandidates:
    """The collision chain. Deterministic, so a retry converges."""

    def identity(self, **overrides: Any) -> MappedIdentity:
        return resolve_identity(claims_with(**overrides), admin_emails=NO_ADMINS)

    def test_should_offer_the_desired_name_first(self) -> None:
        assert username_candidates(self.identity())[0] == 'riya'

    def test_should_offer_three_candidates(self) -> None:
        assert len(username_candidates(self.identity())) == 3

    def test_should_disambiguate_the_second_candidate_with_the_subject_hash(self) -> None:
        second = username_candidates(self.identity())[1]

        assert second.startswith('riya-')
        assert len(second) == len('riya-') + 8

    def test_should_make_the_last_resort_unmistakably_not_a_human_name(self) -> None:
        assert username_candidates(self.identity())[2].startswith('oidc-')

    def test_should_be_stable_across_calls(self) -> None:
        """A counter would accrete `-2`, `-3`; a hash converges on retry."""
        assert username_candidates(self.identity()) == username_candidates(self.identity())

    def test_should_differ_per_subject(self) -> None:
        other = self.identity(sub='a-different-subject')

        assert username_candidates(self.identity())[1] != username_candidates(other)[1]

    def test_should_keep_every_candidate_within_the_model_field_length(self) -> None:
        candidates = username_candidates(self.identity(preferred_username='r' * 200))

        assert candidates
        assert all(len(candidate) <= 150 for candidate in candidates)

    def test_should_deduplicate_when_the_desired_name_is_already_the_last_resort(self) -> None:
        identity = self.identity()
        last_resort = username_candidates(identity)[2]

        collided = MappedIdentity(
            subject=identity.subject,
            username=last_resort,
            username_from_claim=identity.username_from_claim,
            given_name=identity.given_name,
            family_name=identity.family_name,
            is_admin=identity.is_admin,
        )

        assert len(username_candidates(collided)) == 2
