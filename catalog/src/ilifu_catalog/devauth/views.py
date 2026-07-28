"""HTTP endpoints for devauth's fake OIDC issuer.

Every view calls `_require_debug()` first — a second, independent guard
against ever serving a real response when `DEBUG` is false, on top of
`apps.DevAuthConfig.ready()`'s startup-time check. That check only runs if
this app is actually in `INSTALLED_APPS`; this one runs no matter how the
view was reached, including a urlconf mistake that routes here directly
without the app being installed at all. See `ilifu_catalog.devauth`'s module
docstring for why both matter.
"""

from __future__ import annotations

import secrets
from typing import Any

from django.conf import settings
from django.http import (
    Http404,
    HttpRequest,
    HttpResponse,
    HttpResponseBadRequest,
    JsonResponse,
)
from django.middleware.csrf import get_token
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.html import escape
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_http_methods

from ilifu_catalog.devauth import keys
from ilifu_catalog.devauth.fixtures import FIXTURE_USERS, DevUser, find_fixture_user

#: authorization code -> (user_key, nonce). Single-use and short-lived by
#: convention (nothing purges them, but a devauth process is a single dev
#: server that gets restarted often) — deliberately in-memory, the same
#: "nothing survives a restart" trade-off `keys.py` documents for the
#: signing key. Never do this for a real issuer.
_AUTH_CODES: dict[str, tuple[str, str | None]] = {}

#: access_token -> user_key, so `/userinfo` can map a bearer token back to a
#: fixture identity, standing in for a real IdP's server-side session.
_ACCESS_TOKENS: dict[str, str] = {}


def _require_debug() -> None:
    """Raise `Http404` unless `DEBUG` is true.

    A 404 rather than a 500: if this is ever reached under `DEBUG=False`,
    the goal is for the endpoint to look like it was never there, not to
    surface a diagnostic that confirms a fake OIDC issuer exists.
    """
    if not settings.DEBUG:
        raise Http404('devauth is only ever served when DEBUG is true')


def _absolute_url(request: HttpRequest, name: str) -> str:
    return request.build_absolute_uri(reverse(f'devauth:{name}'))


@require_GET
def openid_configuration(request: HttpRequest) -> JsonResponse:
    """`/.well-known/openid-configuration` — the discovery document."""
    _require_debug()
    issuer = _absolute_url(request, 'openid_configuration').rsplit('/.well-known', 1)[0]
    return JsonResponse(
        {
            'issuer': issuer,
            'authorization_endpoint': _absolute_url(request, 'authorize'),
            'token_endpoint': _absolute_url(request, 'token'),
            'userinfo_endpoint': _absolute_url(request, 'userinfo'),
            'jwks_uri': _absolute_url(request, 'jwks'),
            'response_types_supported': ['code'],
            'subject_types_supported': ['public'],
            'id_token_signing_alg_values_supported': ['RS256'],
            'scopes_supported': ['openid', 'email', 'profile'],
        }
    )


@require_http_methods(['GET', 'POST'])
def authorize(request: HttpRequest) -> HttpResponse:
    """`/authorize` — auto-approve with a fixture-user picker.

    Real Keycloak would challenge for credentials and consent here; devauth
    trusts whoever loads the page (it is only ever reachable on a developer
    machine) and just asks which fixture identity to sign in as.
    """
    _require_debug()
    if request.method == 'POST':
        return _authorize_submit(request)
    return _authorize_picker(request)


def _authorize_picker(request: HttpRequest) -> HttpResponse:
    redirect_uri = request.GET.get('redirect_uri', '')
    state = request.GET.get('state', '')
    nonce = request.GET.get('nonce', '')
    client_id = request.GET.get('client_id', '')
    if not redirect_uri or not state:
        return HttpResponseBadRequest('missing redirect_uri or state')

    options = '\n'.join(
        f'<label><input type="radio" name="user_key" value="{escape(user.key)}" required> '
        f'{escape(user.label)}</label><br>'
        for user in FIXTURE_USERS
    )
    # NOTE: this is a raw HTML string rather than a template — devauth ships
    # no templates of its own on purpose, so it cannot be reached by a
    # template loader in a deployment that never installs it. Every
    # interpolated value is therefore escaped by hand here.
    # `redirect_uri`/`state`/`nonce`/`client_id` all arrive on the query
    # string, so anyone able to get a developer to follow a link controls
    # them; reflecting them unescaped would be script execution on the very
    # origin that hosts an issuer capable of minting an
    # `ilifu-software-admin` token.
    body = f"""
    <h1>devauth &mdash; pick a fixture identity</h1>
    <p>Standing in for Keycloak. This page only exists because DEBUG is true.</p>
    <form method="post">
      <input type="hidden" name="csrfmiddlewaretoken" value="{escape(get_token(request))}">
      <input type="hidden" name="redirect_uri" value="{escape(redirect_uri)}">
      <input type="hidden" name="state" value="{escape(state)}">
      <input type="hidden" name="nonce" value="{escape(nonce)}">
      <input type="hidden" name="client_id" value="{escape(client_id)}">
      {options}
      <button type="submit">Continue</button>
    </form>
    """
    return HttpResponse(body)


def _authorize_submit(request: HttpRequest) -> HttpResponse:
    user_key = request.POST.get('user_key', '')
    redirect_uri = request.POST.get('redirect_uri', '')
    state = request.POST.get('state', '')
    nonce = request.POST.get('nonce') or None
    user: DevUser | None = find_fixture_user(user_key)
    if user is None or not redirect_uri:
        return HttpResponseBadRequest('unknown fixture user or missing redirect_uri')

    code = secrets.token_urlsafe(16)
    _AUTH_CODES[code] = (user.key, nonce)
    return redirect(f'{redirect_uri}?code={code}&state={state}')


@csrf_exempt
@require_http_methods(['POST'])
def token(request: HttpRequest) -> JsonResponse:
    """`/token` — exchange a one-time authorization code for a signed id_token."""
    _require_debug()
    entry = _AUTH_CODES.pop(request.POST.get('code', ''), None)
    if entry is None:
        return JsonResponse({'error': 'invalid_grant'}, status=400)

    user_key, nonce = entry
    user = find_fixture_user(user_key)
    if user is None:
        return JsonResponse({'error': 'invalid_grant'}, status=400)

    claims: dict[str, Any] = user.claims()
    if nonce is not None:
        claims = {**claims, 'nonce': nonce}

    access_token = secrets.token_urlsafe(24)
    _ACCESS_TOKENS[access_token] = user.key

    return JsonResponse(
        {
            'access_token': access_token,
            'id_token': keys.issue_id_token(claims),
            'token_type': 'Bearer',
            'expires_in': 300,
        }
    )


@require_GET
def userinfo(request: HttpRequest) -> JsonResponse:
    """`/userinfo` — the claims for whoever `Authorization: Bearer <access_token>` names."""
    _require_debug()
    auth_header = request.headers.get('Authorization', '')
    access_token = auth_header.removeprefix('Bearer ') if auth_header.startswith('Bearer ') else ''
    user = find_fixture_user(_ACCESS_TOKENS.get(access_token, ''))
    if not access_token or user is None:
        return JsonResponse({'error': 'invalid_token'}, status=401)
    return JsonResponse(user.claims())


@require_GET
def jwks(request: HttpRequest) -> JsonResponse:
    """`/jwks` — the public half of devauth's signing key."""
    _require_debug()
    return JsonResponse(keys.jwks())
