"""Access gates for the product screens.

Two gates, both built on this app's own decision of who counts as an admin
— `auth.Group` membership named `ilifu-software-admin`, synced onto the user
by `accounts.backends.IlifuOIDCAuthenticationBackend` on every login from the
configured `ILIFU_ADMIN_EMAILS` allow-list — never on Django's own
`is_staff`/`is_superuser`, which are reserved for the built-in `/admin/` site
and would otherwise conflate two different notions of "admin" that happen to
share a name:

- `login_required` / `LoginRequiredMixin` (Django's own, re-exported here so
  every screen's gate comes from one import) for the catalog and request
  screens — any signed-in user.
- `admin_required` / `AdminRequiredMixin` for the M6 admin screen — signed
  in *and* carrying the `ilifu-software-admin` group.

`ADMIN_GROUP_NAME` lives here rather than in `accounts.claims`, where it used
to sit. It names a Django `auth.Group`, and since admin membership is decided
from an email allow-list rather than a group claim, it has nothing to do with
claims at all. This module is the one that gates on it.
"""

from __future__ import annotations

from collections.abc import Callable
from functools import wraps
from typing import Any, Final, cast

from django.contrib.auth.decorators import login_required as login_required
from django.contrib.auth.mixins import LoginRequiredMixin as LoginRequiredMixin
from django.contrib.auth.mixins import UserPassesTestMixin
from django.contrib.auth.models import AbstractBaseUser, AbstractUser, AnonymousUser
from django.core.exceptions import PermissionDenied
from django.http import HttpRequest, HttpResponse
from django.urls import reverse

#: The `auth.Group` whose membership grants access to the admin screen. Written
#: by `accounts.backends` at login time from `settings.ILIFU_ADMIN_EMAILS`, and
#: read by the two gates below. Persisting the *result* of the allow-list check
#: rather than the address it was checked against is what lets this app gate on
#: admin without storing anyone's email.
ADMIN_GROUP_NAME: Final[str] = 'ilifu-software-admin'

_ViewFunc = Callable[..., HttpResponse]


def user_is_software_admin(user: AbstractBaseUser | AnonymousUser) -> bool:
    """Whether `user` currently carries the `ilifu-software-admin` group.

    An `AnonymousUser` (or anything else that isn't authenticated) is never
    an admin, checked explicitly rather than relying on the group lookup
    alone — `AnonymousUser` has no usable `pk`, and `.groups` on it raises
    rather than returning an empty queryset.

    `request.user` is typed as `AbstractBaseUser | AnonymousUser` generally
    (Django supports pluggable user models without `PermissionsMixin`), but
    `.groups` needs the latter. The `cast` below is safe specifically
    *because* this project never swaps `AUTH_USER_MODEL` away from the
    stock `django.contrib.auth.models.User`, which is a `PermissionsMixin`
    subclass — see `accounts.models`' module docstring.
    """
    if not user.is_authenticated:
        return False
    return cast(AbstractUser, user).groups.filter(name=ADMIN_GROUP_NAME).exists()


#: Where `request_user_is_software_admin` memoises its answer. Set on the
#: request, so it lives exactly as long as the request does.
_ADMIN_CACHE_ATTR: Final[str] = '_ilifu_is_software_admin'


def request_user_is_software_admin(request: HttpRequest) -> bool:
    """`user_is_software_admin` for this request, asked of the database once.

    Group membership cannot change midway through a request, so the second
    caller in a request is asking a question already answered. The admin
    screen has two — `admin_required` gating the view, and `admin_nav_links`
    building the header — and without this the screen's asserted query budget
    grows by one for no work done. Caching on the request rather than in a
    module-level dict is what keeps it correct under concurrency and free of
    anything to invalidate.
    """
    cached: bool | None = getattr(request, _ADMIN_CACHE_ATTR, None)
    if cached is None:
        cached = user_is_software_admin(request.user)
        setattr(request, _ADMIN_CACHE_ATTR, cached)
    return cached


def admin_nav_links(request: HttpRequest) -> list[dict[str, str]]:
    """The header nav entries only an admin should see — today, just one.

    Rendered at the top of the account menu (see `header.py`), not in the
    header's nav row: that row is specified by the handoff and is the same for
    every signed-in user, while the menu is already where everything that
    depends on who you are lives. A list rather than an optional link so a
    second admin-only destination needs no new plumbing.

    The condition lives here, once: a screen that forgot it would either hide
    the admin screen from admins or advertise it to everyone, and both are the
    kind of mistake that survives review because the page still renders.

    This is **discoverability, not access**. `admin_required` is the gate and
    stays the gate — hiding a link has never stopped anyone typing a URL, and
    a test asserts a plain user still gets a 403 from the screen itself.
    """
    if not hasattr(request, 'user') or not request_user_is_software_admin(request):
        return []
    return [{'label': 'admin', 'url': reverse('admin_scan')}]


def admin_required(view_func: _ViewFunc) -> _ViewFunc:
    """Function-view decorator: signed in *and* in the `ilifu-software-admin` group.

    An anonymous request is redirected to log in, exactly like
    `login_required`. An authenticated request that fails the group check
    gets a 403 (`PermissionDenied`), not another login redirect — the person
    is who they say they are, they are just not allowed here.
    """

    @wraps(view_func)
    @login_required
    def wrapped_view(request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        if not request_user_is_software_admin(request):
            raise PermissionDenied('this page requires the ilifu-software-admin group')
        return view_func(request, *args, **kwargs)

    return wrapped_view


class AdminRequiredMixin(LoginRequiredMixin, UserPassesTestMixin):
    """Class-based-view mixin for the M6 admin screen.

    Composes Django's own `LoginRequiredMixin` (anonymous → redirect to
    login) with `UserPassesTestMixin` (authenticated but failing `test_func`
    → 403), so the two gates behave identically whether a screen is written
    as a function view with `admin_required` or a class-based view with
    this mixin.
    """

    def test_func(self) -> bool:
        return user_is_software_admin(self.request.user)  # type: ignore[attr-defined]
