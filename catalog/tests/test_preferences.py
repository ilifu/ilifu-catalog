"""Tests for the app header's controls: theme, sign out, and the admin link.

A theme of shipped-but-unreachable runs through all three. Three themes have
existed since M0 and `UserProfile.theme` has been the highest-precedence
input to `theming.resolve_theme` throughout — but nothing wrote it.
`oidc_logout` was routed and no page linked to it. The admin screen was built,
gated and mounted, and no screen linked to it either, so the only way in was
to know and type the URL.
"""

from __future__ import annotations

import re

import pytest
from django.contrib.auth.models import Group, User
from django.test import Client
from django.urls import reverse

from ilifu_catalog.accounts.permissions import ADMIN_GROUP_NAME
from ilifu_catalog.theming import DEFAULT_THEME

pytestmark = pytest.mark.django_db

PREFERENCES_URL = '/preferences'

#: Every screen carrying the signed-in header. Parametrised so a fourth one
#: cannot appear without the control, the way the stored preference itself
#: was once ignored by every screen at once.
AUTHENTICATED_SCREENS = ['/', '/request', '/admin/scan']


def _squashed(markup: str) -> str:
    """`markup` with every run of whitespace collapsed to one space.

    Attribute order within an element is meaningful to these tests;
    where the formatter chose to break the line is not.
    """
    return re.sub(r'\s+', ' ', markup)


@pytest.fixture
def user() -> User:
    signed_in_user = User.objects.create_user(username='n.mokoena', password='irrelevant')
    signed_in_user.groups.add(Group.objects.get_or_create(name=ADMIN_GROUP_NAME)[0])
    return signed_in_user


@pytest.fixture
def client(user: User) -> Client:
    signed_in = Client()
    signed_in.force_login(user)
    return signed_in


class TestSetTheme:
    def test_should_store_the_theme_when_a_signed_in_user_chooses_one(
        self, client: Client, user: User
    ) -> None:
        client.post(PREFERENCES_URL, {'theme': 'amber', 'next': '/'})

        user.profile.refresh_from_db()
        assert user.profile.theme == 'amber'

    def test_should_apply_the_stored_theme_on_the_next_page_load(self, client: Client) -> None:
        # The whole point of the control: the read path already worked, so
        # this is what makes the round trip real rather than a stored value
        # nothing renders.
        client.post(PREFERENCES_URL, {'theme': 'idia', 'next': '/'})

        assert b'data-theme="idia"' in client.get('/').content

    def test_should_return_to_the_page_the_choice_was_made_on(self, client: Client) -> None:
        response = client.post(PREFERENCES_URL, {'theme': 'amber', 'next': '/request'})

        assert response.status_code == 302
        assert response.headers['Location'] == '/request'

    def test_should_fall_back_to_the_catalog_when_no_return_page_is_given(
        self, client: Client
    ) -> None:
        response = client.post(PREFERENCES_URL, {'theme': 'amber'})

        assert response.headers['Location'] == reverse('software_list')

    def test_should_refuse_to_redirect_to_another_host(self, client: Client, user: User) -> None:
        """`next` comes off a form and is therefore attacker-supplied.

        An open redirect on a POST that also changes state is worth closing
        even though the value here is only ever written by our own template.
        """
        response = client.post(PREFERENCES_URL, {'theme': 'amber', 'next': 'https://evil.example/'})

        assert response.headers['Location'] == reverse('software_list')
        user.profile.refresh_from_db()
        assert user.profile.theme == 'amber'

    @pytest.mark.parametrize('bad_theme', ['', 'chartreuse', 'DARK', '../../etc/passwd'])
    def test_should_ignore_a_theme_the_app_does_not_ship(
        self, client: Client, user: User, bad_theme: str
    ) -> None:
        # An unrecognised `data-theme` falls through to whatever `:root`
        # declares, so storing one would be a silent, permanent wrong render
        # for that user — `resolve_theme` guards the read path for the same
        # reason, and this guards the write path.
        client.post(PREFERENCES_URL, {'theme': bad_theme, 'next': '/'})

        user.profile.refresh_from_db()
        assert user.profile.theme == DEFAULT_THEME

    def test_should_refuse_a_get(self, client: Client) -> None:
        assert client.get(PREFERENCES_URL).status_code == 405

    def test_should_send_an_anonymous_visitor_to_sign_in(self) -> None:
        # Anonymous visitors have no profile to write, and the public list is
        # cached per theme for every visitor — so the control is not offered
        # to them and the endpoint does not serve them either.
        response = Client().post(PREFERENCES_URL, {'theme': 'amber'})

        assert response.status_code == 302
        assert '/oidc/authenticate/' in response.headers['Location']


class TestHeaderControl:
    @pytest.mark.parametrize('url', AUTHENTICATED_SCREENS)
    def test_should_offer_every_shipped_theme_on_every_signed_in_screen(
        self, client: Client, url: str
    ) -> None:
        body = client.get(url).content.decode()

        for theme in ('dark', 'idia', 'amber'):
            assert f'data-theme-choice="{theme}"' in body

    @pytest.mark.parametrize('url', AUTHENTICATED_SCREENS)
    def test_should_offer_sign_out_on_every_signed_in_screen(
        self, client: Client, url: str
    ) -> None:
        body = client.get(url).content.decode()

        assert reverse('oidc_logout') in body
        assert 'data-sign-out' in body

    def test_should_mark_the_active_theme_so_it_reads_as_chosen(self, client: Client) -> None:
        client.post(PREFERENCES_URL, {'theme': 'idia', 'next': '/'})

        # Whitespace-normalised: the two attributes are on one element but
        # the formatter is free to put them on separate lines, and that is
        # not what this test is about.
        body = _squashed(client.get('/').content.decode())

        assert 'data-theme-choice="idia" aria-checked="true"' in body
        assert 'data-theme-choice="amber" aria-checked="false"' in body

    def test_should_return_to_the_current_screen_after_choosing_a_theme(
        self, client: Client
    ) -> None:
        body = client.get('/request').content.decode()

        assert 'value="/request"' in body

    def test_should_not_offer_the_control_to_an_anonymous_visitor(self) -> None:
        """The public list has no user block, so it has nothing to hang this on.

        It is also cached per theme for every visitor, so a per-visitor
        control there would be actively wrong.
        """
        body = Client().get('/').content.decode()

        assert 'data-theme-choice' not in body
        assert 'data-sign-out' not in body

    def test_should_sign_out_by_post_rather_than_by_a_link(self, client: Client) -> None:
        # Signing out changes state, so it must not be reachable by anything
        # that prefetches or crawls a GET.
        body = client.get('/').content.decode()
        squashed = _squashed(body)
        sign_out_block = squashed[: squashed.index('data-sign-out')]

        assert sign_out_block.rindex('method="post"') > sign_out_block.rindex('<form') - 1

    def test_should_actually_sign_the_user_out_when_the_control_is_used(
        self, client: Client
    ) -> None:
        response = client.post(reverse('oidc_logout'))

        assert response.status_code == 302
        assert '_auth_user_id' not in client.session


class TestWordmark:
    """`ilifu / software`, top left, is the way back to the catalogue.

    The convention every site follows, and the only way back from the request
    and admin screens that does not depend on the browser's back button.
    """

    @pytest.mark.parametrize('url', AUTHENTICATED_SCREENS)
    def test_should_link_the_wordmark_home_on_every_signed_in_screen(
        self, client: Client, url: str
    ) -> None:
        body = _squashed(client.get(url).content.decode())

        assert f'<a class="app-header__wordmark" href="{reverse("software_list")}"' in body

    def test_should_link_the_wordmark_home_for_an_anonymous_visitor(self) -> None:
        # The public list is the root too, so the wordmark is still a way
        # back there from wherever a link dropped someone.
        body = _squashed(Client().get('/').content.decode())

        assert f'<a class="app-header__wordmark" href="{reverse("software_list")}"' in body

    def test_should_keep_the_wordmark_two_toned(self, client: Client) -> None:
        # The design draws `ilifu` at 700 and `software` at 500 with a dim
        # slash between; making it a link must not flatten that into one word.
        body = _squashed(client.get('/').content.decode())

        assert 'app-header__wordmark-brand">ilifu<' in body
        assert 'app-header__wordmark-product">software<' in body


class TestHeaderIdentity:
    """What the header calls the signed-in person.

    Not their username: Keycloak's `preferred_username` is a bare first name
    on the ilifu realm (`jeremy`), which is both less informative than their
    name and — on a realm that used email-shaped usernames — would print the
    one thing this application deliberately never stores onto every page.
    """

    @pytest.mark.parametrize('url', AUTHENTICATED_SCREENS)
    def test_should_show_the_full_name_on_every_signed_in_screen(
        self, client: Client, user: User, url: str
    ) -> None:
        user.first_name = 'Nomsa'
        user.last_name = 'Mokoena'
        user.save(update_fields=['first_name', 'last_name'])

        body = _squashed(client.get(url).content.decode())

        assert '<span class="app-header__username">Nomsa Mokoena</span>' in body

    def test_should_fall_back_to_the_username_when_no_name_is_stored(self, client: Client) -> None:
        """A break-glass `createsuperuser` account has no name claims at all."""
        body = _squashed(client.get('/').content.decode())

        assert '<span class="app-header__username">n.mokoena</span>' in body

    @pytest.mark.parametrize('url', AUTHENTICATED_SCREENS)
    def test_should_not_render_a_stored_address_even_if_one_somehow_exists(
        self, client: Client, user: User, url: str
    ) -> None:
        """The regression guard, driven from the direction a regression comes from.

        Nothing in the app writes `User.email` any more, so this fills it by
        hand — the state a reintroduced `email=` argument in
        `accounts.backends`, or `OIDC_STORE_ID_TOKEN`, would produce — and
        asserts the header still does not put it on the page. Asserting merely
        that the markup contains no `@` would be both weaker and wrong: Alpine
        directives are spelled `@click`.
        """
        user.email = 'leaked@example.ac.za'
        user.save(update_fields=['email'])

        body = client.get(url).content.decode()

        assert 'leaked@example.ac.za' not in body

    def test_should_return_an_empty_name_for_an_anonymous_user(self) -> None:
        """Unreachable today — every call site sits behind a login gate — but
        `views_public.software_route` dispatches on authentication state, so
        an anonymous request is one refactor away, and `AnonymousUser` has no
        `get_full_name` to crash on.
        """
        from django.contrib.auth.models import AnonymousUser
        from django.test import RequestFactory

        from ilifu_catalog.header import header_display_name

        request = RequestFactory().get('/')
        request.user = AnonymousUser()

        assert header_display_name(request) == ''

    @pytest.mark.parametrize(
        ('display', 'expected'),
        [
            ('Nomsa Mokoena', 'nm'),
            ('n.mokoena', 'nm'),
            ('n_mokoena', 'nm'),
            ('n-mokoena', 'nm'),
            # A bare first name is what the ilifu realm actually sends, and it
            # used to yield a single character in a two-character avatar.
            ('jeremy', 'je'),
            ('Jan van der Merwe', 'jv'),
            ('x', 'x'),
        ],
    )
    def test_should_take_two_initials_from_any_shape_of_name(
        self, display: str, expected: str
    ) -> None:
        from ilifu_catalog.software.views_catalog import _initials

        assert _initials(display) == expected


class TestAdminLink:
    """The admin screen is reachable from the header, for admins only.

    `admin_required` already refuses everyone else at the view, so this is
    about discoverability rather than access: an unlinked screen is one only
    somebody who already knows the URL can use.
    """

    @pytest.fixture
    def plain_client(self) -> Client:
        plain_user = User.objects.create_user(username='r.plain', password='irrelevant')
        signed_in = Client()
        signed_in.force_login(plain_user)
        return signed_in

    @pytest.mark.parametrize('url', ['/', '/request'])
    def test_should_offer_the_admin_screen_to_an_admin(self, client: Client, url: str) -> None:
        body = client.get(url).content.decode()

        assert reverse('admin_scan') in body
        assert 'data-admin-link' in body

    @pytest.mark.parametrize('url', ['/', '/request'])
    def test_should_not_offer_the_admin_screen_to_a_plain_user(
        self, plain_client: Client, url: str
    ) -> None:
        body = plain_client.get(url).content.decode()

        assert 'data-admin-link' not in body

    def test_should_not_offer_the_admin_screen_to_an_anonymous_visitor(self) -> None:
        body = Client().get('/').content.decode()

        assert 'data-admin-link' not in body

    def test_should_offer_the_admin_screen_from_the_admin_screen_too(self, client: Client) -> None:
        """A menu is a stable list of destinations, unlike the nav row.

        The nav row omits a link to the page you are on, because there a
        self-link is one users only click by mistake. A menu is read as "here
        is everywhere you can go", and an entry appearing and disappearing
        depending on the current page makes that list untrustworthy — so this
        one is offered consistently wherever an admin is.
        """
        body = client.get('/admin/scan').content.decode()

        assert 'data-admin-link' in body

    def test_should_ask_the_database_who_you_are_only_once_per_request(
        self, client: Client, django_assert_num_queries: object
    ) -> None:
        """The admin screen gates *and* renders the link, from one answer.

        Group membership cannot change mid-request, so a second lookup is a
        question already answered — and the admin screen's asserted query
        budget would otherwise grow by one for no work done.
        """
        from django.test import RequestFactory

        from ilifu_catalog.accounts.permissions import request_user_is_software_admin

        request = RequestFactory().get('/')
        request.user = User.objects.get(username='n.mokoena')  # type: ignore[attr-defined]

        with django_assert_num_queries(1):  # type: ignore[operator]
            assert request_user_is_software_admin(request) is True
            assert request_user_is_software_admin(request) is True

    def test_should_still_refuse_a_plain_user_who_types_the_url(self, plain_client: Client) -> None:
        """Hiding the link is not the gate, and must not be mistaken for one."""
        assert plain_client.get('/admin/scan').status_code == 403
