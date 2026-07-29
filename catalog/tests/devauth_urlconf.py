"""Test-only urlconf that mounts devauth unconditionally.

Real code never does this: `ilifu_catalog.urls._devauth_urlpatterns` only
ever mounts `ilifu_catalog.devauth.urls` when `settings.DEBUG` is true. This
module exists purely so `test_devauth.py` can prove the *second*,
independent guard (`ilifu_catalog.devauth.views._require_debug`) holds on
its own — even under a urlconf that always routes to devauth, hitting any
of its endpoints while `DEBUG` is false must still fail, exactly as if the
mistake in `ilifu_catalog.urls` that was supposed to prevent this had never
been made.
"""

from django.urls import include, path

urlpatterns = [
    path('dev-oidc/', include('ilifu_catalog.devauth.urls')),
]
