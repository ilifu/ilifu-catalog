"""Authentication and per-user preferences for the ilifu Software Catalog.

OIDC (Keycloak in production, `ilifu_catalog.devauth` in development) signs
users in; admin access is gated on the `ilifu-software-admin` group/role
claim. See `claims.py` for the claim-mapping rules.
"""
