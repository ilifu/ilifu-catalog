"""Test-only urlconf mounting both the real OIDC routes and devauth.

`ilifu_catalog.urls` only ever mounts `ilifu_catalog.devauth.urls` when
`settings.DEBUG` is true (and does so unconditionally for
`ilifu_catalog.accounts.urls`, real OIDC login/callback/logout). This module
mirrors exactly that shape for `test_auth_flow.py`'s full round-trip test,
which needs both mounted at once regardless of the `DEBUG` value in force
when `ilifu_catalog.urls` itself was first imported by the test session.
"""

from django.urls import include, path

urlpatterns = [
    path('oidc/', include('ilifu_catalog.accounts.urls')),
    path('dev-oidc/', include('ilifu_catalog.devauth.urls')),
]
