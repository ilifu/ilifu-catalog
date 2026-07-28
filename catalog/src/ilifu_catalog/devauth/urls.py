"""Routes for devauth's fake OIDC issuer.

Importing this module has no side effects that depend on `DEBUG` — the
per-request guard lives in `views._require_debug`, not here — so it stays
safe to `include()` unconditionally from a test-only urlconf that wants to
exercise both the "mounted and DEBUG is true" and "mounted but DEBUG is
false" cases. The *real* app only ever mounts it conditionally; see
`ilifu_catalog.urls`.
"""

from __future__ import annotations

from django.urls import path

from ilifu_catalog.devauth import views

app_name = 'devauth'

urlpatterns = [
    path(
        '.well-known/openid-configuration',
        views.openid_configuration,
        name='openid_configuration',
    ),
    path('authorize', views.authorize, name='authorize'),
    path('token', views.token, name='token'),
    path('userinfo', views.userinfo, name='userinfo'),
    path('jwks', views.jwks, name='jwks'),
]
