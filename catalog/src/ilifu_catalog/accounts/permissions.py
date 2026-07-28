"""Access gates for the product screens.

Two gates, both built on this app's own decision of who counts as an admin
— `auth.Group` membership named `ilifu-software-admin`, synced onto the user
by `accounts.backends.IlifuOIDCAuthenticationBackend` on every login — never
on Django's own `is_staff`/`is_superuser`, which are reserved for the
built-in `/admin/` site and would otherwise conflate two different notions
of "admin" that happen to share a name:

- `login_required` / `LoginRequiredMixin` (Django's own, re-exported here so
  every screen's gate comes from one import) for the catalog and request
  screens — any signed-in user.
- `admin_required` / `AdminRequiredMixin` for the M6 admin screen — signed
  in *and* carrying the `ilifu-software-admin` group.
"""

from __future__ import annotations

from collections.abc import Callable
from functools import wraps
from typing import Any, cast

from django.contrib.auth.decorators import login_required as login_required
from django.contrib.auth.mixins import LoginRequiredMixin as LoginRequiredMixin
from django.contrib.auth.mixins import UserPassesTestMixin
from django.contrib.auth.models import AbstractBaseUser, AbstractUser, AnonymousUser
from django.core.exceptions import PermissionDenied
from django.http import HttpRequest, HttpResponse

from ilifu_catalog.accounts.claims import ADMIN_GROUP_NAME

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
        if not user_is_software_admin(request.user):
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
