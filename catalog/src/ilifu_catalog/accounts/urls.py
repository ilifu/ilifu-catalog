"""Login/callback/logout routes.

Delegates entirely to `mozilla_django_oidc`'s own views — there is no
ilifu-specific behaviour at the HTTP layer, only in the auth backend
(`accounts.backends`) those views call into. Kept unnamespaced (no
`app_name`) so the route names `mozilla_django_oidc` and its documentation
use directly (``oidc_authentication_init``, ``oidc_authentication_callback``,
``oidc_logout``) resolve without a prefix — `settings.LOGIN_URL` names
``oidc_authentication_init`` directly for the same reason.
"""

from __future__ import annotations

from django.urls import URLPattern, URLResolver, include, path

urlpatterns: list[URLPattern | URLResolver] = [
    path('', include('mozilla_django_oidc.urls')),
]
