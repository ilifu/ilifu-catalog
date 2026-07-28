"""Tests for `ilifu_catalog.accounts.claims` — the OIDC claims → identity mapping.

This module sits under the project's 100%-coverage gate and is the
highest-risk code in the auth surface: too strict locks admins out, too
loose lets anyone in. Every test below is written against that failure mode,
not against line coverage for its own sake — each one names a concrete claim
shape a real (or hostile) identity provider could plausibly send.

No Django, no database: `claims.py` is a pure function of its input, so
every test here is a bare dict in, a value out.
"""

from __future__ import annotations

from typing import Any

import pytest

from ilifu_catalog.accounts.claims import (
    ADMIN_GROUP_NAME,
    ClaimsError,
    MappedIdentity,
    is_admin_claims,
    resolve_identity,
)


class TestIsAdminClaims:
    """Boundary tests for the admin decision alone."""

    def test_should_deny_admin_when_claims_has_no_groups_or_realm_access(self) -> None:
        assert is_admin_claims({'sub': 'user-1'}) is False

    def test_should_deny_admin_when_claims_dict_is_completely_empty(self) -> None:
        assert is_admin_claims({}) is False

    def test_should_grant_admin_when_groups_contains_the_admin_group_with_leading_slash(
        self,
    ) -> None:
        assert is_admin_claims({'groups': ['/ilifu-software-admin']}) is True

    def test_should_grant_admin_when_groups_contains_the_admin_group_without_leading_slash(
        self,
    ) -> None:
        assert is_admin_claims({'groups': ['ilifu-software-admin']}) is True

    def test_should_grant_admin_when_the_user_is_in_other_groups_too(self) -> None:
        claims = {'groups': ['/some-other-group', '/ilifu-software-admin', '/a-third-group']}
        assert is_admin_claims(claims) is True

    def test_should_deny_admin_when_groups_only_contains_unrelated_groups(self) -> None:
        claims = {'groups': ['/some-other-group', '/a-third-group']}
        assert is_admin_claims(claims) is False

    def test_should_grant_admin_when_realm_access_roles_contains_the_admin_group(self) -> None:
        claims = {'realm_access': {'roles': ['offline_access', 'ilifu-software-admin']}}
        assert is_admin_claims(claims) is True

    def test_should_deny_admin_when_realm_access_has_no_roles_key(self) -> None:
        assert is_admin_claims({'realm_access': {}}) is False

    def test_should_deny_admin_when_realm_access_roles_do_not_include_the_admin_group(
        self,
    ) -> None:
        claims = {'realm_access': {'roles': ['offline_access', 'uma_authorization']}}
        assert is_admin_claims(claims) is False

    def test_should_grant_admin_when_admin_group_is_in_groups_but_absent_from_realm_access(
        self,
    ) -> None:
        claims = {
            'groups': ['/ilifu-software-admin'],
            'realm_access': {'roles': ['offline_access']},
        }
        assert is_admin_claims(claims) is True

    def test_should_grant_admin_when_admin_group_is_in_realm_access_but_absent_from_groups(
        self,
    ) -> None:
        claims = {
            'groups': ['/some-other-group'],
            'realm_access': {'roles': ['ilifu-software-admin']},
        }
        assert is_admin_claims(claims) is True

    # -- unexpected shapes: must fail closed, never raise --------------------

    def test_should_deny_admin_when_groups_is_a_single_string_instead_of_a_list(self) -> None:
        # A hostile or misconfigured IdP sending "groups": "ilifu-software-admin"
        # must not be treated as a one-element list by accident.
        assert is_admin_claims({'groups': 'ilifu-software-admin'}) is False

    def test_should_deny_admin_when_groups_is_none(self) -> None:
        assert is_admin_claims({'groups': None}) is False

    def test_should_deny_admin_when_groups_is_a_dict(self) -> None:
        assert is_admin_claims({'groups': {'ilifu-software-admin': True}}) is False

    def test_should_ignore_non_string_entries_in_groups_without_raising(self) -> None:
        claims = {
            'groups': [None, 42, {'nested': 'dict'}, ['nested', 'list'], 'ilifu-software-admin']
        }
        assert is_admin_claims(claims) is True

    def test_should_deny_admin_when_groups_contains_only_non_string_entries(self) -> None:
        assert is_admin_claims({'groups': [None, 42, {'a': 1}]}) is False

    def test_should_deny_admin_when_realm_access_is_a_list_not_a_dict(self) -> None:
        assert is_admin_claims({'realm_access': ['ilifu-software-admin']}) is False

    def test_should_deny_admin_when_realm_access_is_a_string(self) -> None:
        assert is_admin_claims({'realm_access': 'ilifu-software-admin'}) is False

    def test_should_deny_admin_when_realm_access_roles_is_a_string_not_a_list(self) -> None:
        claims = {'realm_access': {'roles': 'ilifu-software-admin'}}
        assert is_admin_claims(claims) is False

    def test_should_ignore_non_string_entries_in_realm_access_roles(self) -> None:
        claims = {'realm_access': {'roles': [None, 7, 'ilifu-software-admin']}}
        assert is_admin_claims(claims) is True

    def test_should_deny_admin_when_claims_itself_is_none(self) -> None:
        assert is_admin_claims(None) is False  # type: ignore[arg-type]

    def test_should_deny_admin_when_claims_itself_is_a_list(self) -> None:
        assert is_admin_claims(['ilifu-software-admin']) is False  # type: ignore[arg-type]

    def test_should_deny_admin_when_claims_itself_is_a_bare_string(self) -> None:
        assert is_admin_claims('ilifu-software-admin') is False  # type: ignore[arg-type]

    # -- exact match, not prefix; case-sensitive -----------------------------

    def test_should_deny_admin_for_a_group_that_merely_starts_with_the_admin_group_name(
        self,
    ) -> None:
        assert is_admin_claims({'groups': ['/ilifu-software-admin-readonly']}) is False

    def test_should_deny_admin_for_a_nested_group_whose_leaf_segment_matches(self) -> None:
        # Only a single leading slash (top-level group) is stripped; a nested
        # path is a different, more specific group and must not match.
        assert is_admin_claims({'groups': ['/parent/ilifu-software-admin']}) is False

    def test_should_deny_admin_for_a_role_that_merely_contains_the_admin_group_name(
        self,
    ) -> None:
        claims = {'realm_access': {'roles': ['not-ilifu-software-admin-at-all']}}
        assert is_admin_claims(claims) is False

    def test_should_deny_admin_when_group_case_does_not_match_exactly(self) -> None:
        assert is_admin_claims({'groups': ['/Ilifu-Software-Admin']}) is False
        assert is_admin_claims({'groups': ['/ILIFU-SOFTWARE-ADMIN']}) is False

    def test_should_deny_admin_when_group_has_incidental_whitespace(self) -> None:
        assert is_admin_claims({'groups': [' ilifu-software-admin ']}) is False

    def test_should_name_the_admin_group_constant_exactly(self) -> None:
        assert ADMIN_GROUP_NAME == 'ilifu-software-admin'


class TestResolveIdentity:
    """Tests for the full claims → `MappedIdentity` mapping."""

    def test_should_map_a_full_claims_dict_to_a_mapped_identity(self) -> None:
        claims = {
            'sub': 'f47ac10b-58cc-4372-a567-0e02b2c3d479',
            'email': 'researcher@example.ac.za',
            'name': 'Riya Patel',
            'groups': ['/ilifu-software-admin'],
        }

        identity = resolve_identity(claims)

        assert identity == MappedIdentity(
            subject='f47ac10b-58cc-4372-a567-0e02b2c3d479',
            email='researcher@example.ac.za',
            display_name='Riya Patel',
            is_admin=True,
        )

    def test_should_deny_admin_by_default_for_an_ordinary_user(self) -> None:
        claims = {'sub': 'user-1', 'email': 'plain@example.ac.za', 'name': 'Plain User'}

        identity = resolve_identity(claims)

        assert identity.is_admin is False

    def test_should_prefer_preferred_username_over_email_for_display_name_when_name_is_absent(
        self,
    ) -> None:
        claims = {'sub': 'user-2', 'email': 'user2@example.ac.za', 'preferred_username': 'user2'}

        identity = resolve_identity(claims)

        assert identity.display_name == 'user2'

    def test_should_fall_back_to_email_for_display_name_when_name_and_username_are_absent(
        self,
    ) -> None:
        claims = {'sub': 'user-3', 'email': 'user3@example.ac.za'}

        identity = resolve_identity(claims)

        assert identity.display_name == 'user3@example.ac.za'

    def test_should_fall_back_to_subject_for_display_name_when_nothing_else_is_present(
        self,
    ) -> None:
        claims = {'sub': 'user-4'}

        identity = resolve_identity(claims)

        assert identity.display_name == 'user-4'
        assert identity.email == ''

    def test_should_ignore_a_non_string_email_claim(self) -> None:
        claims = {'sub': 'user-5', 'email': 12345}

        identity = resolve_identity(claims)

        assert identity.email == ''

    def test_should_raise_claims_error_when_sub_is_missing_entirely(self) -> None:
        with pytest.raises(ClaimsError):
            resolve_identity({'email': 'no-subject@example.ac.za'})

    def test_should_raise_claims_error_when_sub_is_an_empty_string(self) -> None:
        with pytest.raises(ClaimsError):
            resolve_identity({'sub': ''})

    def test_should_raise_claims_error_when_sub_is_not_a_string(self) -> None:
        with pytest.raises(ClaimsError):
            resolve_identity({'sub': 12345})

    def test_should_raise_claims_error_when_claims_is_not_a_mapping(self) -> None:
        with pytest.raises(ClaimsError):
            resolve_identity(None)  # type: ignore[arg-type]

    def test_should_raise_claims_error_when_claims_is_a_bare_list(self) -> None:
        with pytest.raises(ClaimsError):
            resolve_identity(['sub', 'user-1'])  # type: ignore[arg-type]

    def test_mapped_identity_should_be_frozen(self) -> None:
        identity = resolve_identity({'sub': 'user-1'})
        with pytest.raises(AttributeError):
            identity.subject = 'someone-else'  # type: ignore[misc]


@pytest.mark.parametrize(
    'claims',
    [
        {'sub': 'user-1', 'groups': [], 'realm_access': {'roles': []}},
        {'sub': 'user-1', 'groups': [], 'realm_access': None},
        {'sub': 'user-1'},
    ],
)
def test_should_deny_admin_across_a_spread_of_empty_but_well_formed_claims(
    claims: dict[str, Any],
) -> None:
    assert resolve_identity(claims).is_admin is False
