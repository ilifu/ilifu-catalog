"""Tests for `manage.py revoke_software_admins`.

Removing someone from `ILIFU_ADMIN_EMAILS` and redeploying does *not* revoke
their access: admin membership is re-derived at login, and their existing
session keeps working until it expires — up to `SESSION_COOKIE_AGE`, two weeks
by default. This command is the second half of a revocation, and the tests
below are written against the two things that make doing it by hand go wrong:

- clearing the group is not enough on its own if sessions survive;
- deleting the session *rows* is not enough either, because `SESSION_ENGINE`
  is `cached_db`, whose `load()` reads the cache first and trusts it.

The last test is the one that matters: an admin holding a live session must be
refused *after* the command runs, without waiting for anything to expire.
"""

from __future__ import annotations

import io

import pytest
from django.contrib.auth.models import Group, User
from django.contrib.sessions.models import Session
from django.core.cache import caches
from django.core.management import call_command
from django.test import Client

from ilifu_catalog.accounts.permissions import ADMIN_GROUP_NAME

pytestmark = pytest.mark.django_db

SCAN_URL = '/admin/scan'


def _run() -> str:
    out = io.StringIO()
    call_command('revoke_software_admins', stdout=out)
    return out.getvalue()


@pytest.fixture
def admin() -> User:
    user = User.objects.create_user(username='an.admin', password='irrelevant')
    user.groups.add(Group.objects.get_or_create(name=ADMIN_GROUP_NAME)[0])
    return user


def test_should_remove_every_member_of_the_admin_group(admin: User) -> None:
    _run()

    assert not admin.groups.filter(name=ADMIN_GROUP_NAME).exists()


def test_should_leave_the_group_itself_in_place(admin: User) -> None:
    """The group is the gate. Deleting it would make the next login recreate it,
    but `permissions.user_is_software_admin` would 500 on nothing in between.
    """
    _run()

    assert Group.objects.filter(name=ADMIN_GROUP_NAME).exists()


def test_should_not_delete_any_user(admin: User) -> None:
    """Revoking privilege is not deleting people. Their requests survive too."""
    _run()

    assert User.objects.filter(pk=admin.pk).exists()


def test_should_delete_every_session(admin: User) -> None:
    signed_in = Client()
    signed_in.force_login(admin)
    assert Session.objects.count() == 1

    _run()

    assert Session.objects.count() == 0


def test_should_clear_the_session_cache_as_well_as_the_table(admin: User) -> None:
    """The trap that makes this a command rather than a documented procedure.

    `cached_db.SessionStore.load()` reads the cache before the database and
    trusts what it finds, so deleting `django_session` rows alone signs nobody
    out until the cache entry expires on its own.
    """
    caches['default'].set('a-key-that-should-not-survive', 'value')

    _run()

    assert caches['default'].get('a-key-that-should-not-survive') is None


def test_should_refuse_a_previously_signed_in_admin_immediately(admin: User) -> None:
    """The whole point, asserted end to end through the real gate."""
    signed_in = Client()
    signed_in.force_login(admin)
    assert signed_in.get(SCAN_URL).status_code == 200

    _run()

    assert signed_in.get(SCAN_URL).status_code != 200


def test_should_report_what_it_did(admin: User) -> None:
    output = _run()

    assert 'an.admin' not in output, 'an operator log should not need to name people'
    # The full phrase, not a bare '1' — that used to pass on
    # "revoked 0 admin(s), ended 11 session(s)".
    assert 'revoked 1 admin(s)' in output


def test_should_succeed_when_there_are_no_admins_at_all() -> None:
    """Run on a fresh database, before anyone has ever signed in.

    The group is created lazily at first login, so it may not exist yet — and
    a revocation command that crashes when there is nothing to revoke is one
    nobody will reach for under pressure.
    """
    output = _run()

    assert 'revoked 0 admin(s)' in output
