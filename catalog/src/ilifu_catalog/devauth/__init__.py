"""An in-process OIDC issuer, mounted only when `DEBUG` is true.

Real ilifu authentication is Keycloak; this package stands in for it on a
developer machine so the whole OIDC code path — including
`accounts.backends.IlifuOIDCAuthenticationBackend` and `accounts.claims` — is
exercised end to end without a Keycloak instance. It issues the *same* claim
shape real Keycloak does (`sub`, `email`, `name`, `groups`,
`realm_access.roles`), so only the token *source* differs between
development and production; nothing downstream of the token has to know or
care which one it is talking to.

Every entry point here is guarded twice against ever running with
`DEBUG=False` — see `apps.py` and `views.py` — because a settings mistake
that mounts a fake issuer in production is a total authentication bypass:
anyone could mint themselves a token in the `ilifu-software-admin` group.
"""
