"""Signed-in user identity for the hosted UI.

In the hosted deployment, CloudFront + Lambda@Edge (aws-samples/cloudfront-authorization-at-edge)
is the authentication gate: unauthenticated requests never reach this app. The edge sets the
Cognito ID token as an HttpOnly cookie, which the browser sends with every request.

This module re-verifies that token in the app (defense in depth) and derives the user identity
used for conversation memory. It fails closed: any missing, invalid, expired, or wrong-audience
token -> no user -> the app renders nothing but a sign-in prompt.

Configuration comes from the task environment set by the CDK stack (COGNITO_*); if it is
missing, every request is denied.
"""

import os

import jwt
from jwt import PyJWKClient

REGION = os.getenv("COGNITO_REGION") or os.getenv("AWS_REGION", "")
USER_POOL_ID = os.getenv("COGNITO_USER_POOL_ID", "")
CLIENT_ID = os.getenv("COGNITO_CLIENT_ID", "")
REQUIRED_GROUP = os.getenv("COGNITO_REQUIRED_GROUP", "")

_ISSUER = f"https://cognito-idp.{REGION}.amazonaws.com/{USER_POOL_ID}"
_jwks = PyJWKClient(f"{_ISSUER}/.well-known/jwks.json", cache_keys=True) if USER_POOL_ID else None


def _id_token_from(cookies) -> str | None:
    # Auth@Edge (amplify cookie naming): CognitoIdentityServiceProvider.<clientId>.<username>.idToken
    prefix = f"CognitoIdentityServiceProvider.{CLIENT_ID}."
    for name, value in (cookies or {}).items():
        if name.startswith(prefix) and name.endswith(".idToken") and value:
            return value
    return None


def current_user(cookies) -> dict | None:
    """Return {"sub", "email", "groups"} for a valid signed-in user, else None (fail closed)."""
    if not (_jwks and REGION and CLIENT_ID):
        return None  # not configured -> deny
    token = _id_token_from(cookies)
    if not token:
        return None
    try:
        key = _jwks.get_signing_key_from_jwt(token).key
        claims = jwt.decode(
            token,
            key,
            algorithms=["RS256"],
            audience=CLIENT_ID,
            issuer=_ISSUER,
            options={"require": ["exp", "iat", "sub", "aud", "iss"]},
        )
    except Exception:
        return None
    if claims.get("token_use") != "id":
        return None
    groups = claims.get("cognito:groups") or []
    if REQUIRED_GROUP and REQUIRED_GROUP not in groups:
        return None
    return {"sub": claims["sub"], "email": claims.get("email", ""), "groups": groups}
