"""OAuth 2.0 authorization server for the Mail List Shield application.

This lets third-party apps such as Claude call the MailListShield API on a
user's behalf. The flow, as Claude runs it:

1. Claude reads /.well-known/oauth-authorization-server to find our endpoints.
2. Claude registers itself at /oauth/register (Dynamic Client Registration).
3. The user is sent to /oauth/authorize, logs in the usual way (password,
   two-factor or Google) and approves the request on the consent page.
4. Claude exchanges the returned code at /oauth/token (with PKCE) for an
   access token and a refresh token.
5. Claude calls the MCP server with "Authorization: Bearer <access token>",
   and the MCP server forwards it to /api/*, which accepts it like an API key.

The objects in this module are attached to the app in create_app().
"""

import ipaddress
import time
from urllib.parse import urlsplit

from flask import current_app
from sqlalchemy import delete, update
from authlib.integrations.flask_oauth2 import AuthorizationServer
from authlib.oauth2.rfc6749 import grants
from authlib.oauth2.rfc7591 import ClientRegistrationEndpoint
from authlib.oauth2.rfc7591.errors import InvalidRedirectURIError
from authlib.oauth2.rfc7636 import CodeChallenge

from app import db
from app.models import (
    OAuth2AuthorizationCode,
    OAuth2Client,
    OAuth2Token,
    Users,
    hash_token,
)

# The only scope we issue: validate emails (spends credits) and read the balance
DEFAULT_SCOPE = "validate"


def query_client(client_id):
    """Load a registered client by its client_id."""
    return OAuth2Client.query.filter_by(client_id=client_id).first()


def save_token(token, request):
    """Store a newly issued token pair, keeping only hashes of the tokens.

    Authlib returns the plaintext token dict to the client after this runs,
    so we must not modify it here.
    """
    item = OAuth2Token(
        client_id=request.client.client_id,
        user_id=request.user.id,
        token_type=token.get("token_type", "Bearer"),
        access_token=hash_token(token["access_token"]),
        refresh_token=(
            hash_token(token["refresh_token"]) if token.get("refresh_token") else None
        ),
        scope=token.get("scope", ""),
        expires_in=token.get("expires_in", 0),
    )
    db.session.add(item)
    db.session.commit()


authorization = AuthorizationServer(query_client=query_client, save_token=save_token)


class AuthorizationCodeGrant(grants.AuthorizationCodeGrant):
    """Authorization code grant. PKCE is enforced by CodeChallenge(required=True)."""

    # "none" is how public clients (Claude via DCR, Claude Code) authenticate
    TOKEN_ENDPOINT_AUTH_METHODS = ["client_secret_basic", "client_secret_post", "none"]

    def save_authorization_code(self, code, request):
        item = OAuth2AuthorizationCode(
            code=code,
            client_id=request.client.client_id,
            redirect_uri=request.payload.redirect_uri,
            scope=request.scope,
            user_id=request.user.id,
            code_challenge=request.payload.data.get("code_challenge"),
            code_challenge_method=request.payload.data.get("code_challenge_method"),
        )
        db.session.add(item)
        db.session.commit()
        return item

    def query_authorization_code(self, code, client):
        """Find the code and consume it in the same step.

        Two simultaneous token requests with the same code can both find it,
        but only one DELETE removes the row, so only that request gets a token.
        """
        item = OAuth2AuthorizationCode.query.filter_by(
            code=code, client_id=client.client_id
        ).first()
        if not item:
            return None
        # Keep the loaded fields after the row is gone; Authlib still reads them
        db.session.expunge(item)
        deleted = db.session.execute(
            delete(OAuth2AuthorizationCode).where(OAuth2AuthorizationCode.id == item.id)
        ).rowcount
        db.session.commit()
        if deleted == 1 and not item.is_expired():
            return item

    def delete_authorization_code(self, authorization_code):
        # Already consumed in query_authorization_code
        pass

    def authenticate_user(self, authorization_code):
        return db.session.get(Users, authorization_code.user_id)


class RefreshTokenGrant(grants.RefreshTokenGrant):
    """Refresh token grant with rotation: every refresh issues a new refresh
    token and revokes the old pair, as OAuth 2.1 requires for public clients."""

    TOKEN_ENDPOINT_AUTH_METHODS = ["client_secret_basic", "client_secret_post", "none"]
    INCLUDE_NEW_REFRESH_TOKEN = True

    def authenticate_refresh_token(self, refresh_token):
        """Find a usable refresh token and claim it in the same step.

        The conditional UPDATE only matches a token nobody has used yet, so of
        two simultaneous refreshes with the same token, only one gets a new pair.
        """
        token = OAuth2Token.find_by_refresh_token(refresh_token)
        if not token or not token.is_refresh_token_valid():
            return None
        claimed = db.session.execute(
            update(OAuth2Token)
            .where(
                OAuth2Token.id == token.id, OAuth2Token.refresh_token_revoked_at == 0
            )
            .values(refresh_token_revoked_at=int(time.time()))
        ).rowcount
        db.session.commit()
        if claimed == 1:
            return token

    def authenticate_user(self, refresh_token):
        return db.session.get(Users, refresh_token.user_id)

    def revoke_old_credential(self, refresh_token):
        refresh_token.revoke()


def is_loopback_redirect(uri):
    """True for http://localhost:<port>/... and http://127.0.0.1:<port>/...,
    which native apps such as Claude Code use for their redirect."""
    parts = urlsplit(uri)
    if parts.scheme != "http" or not parts.hostname:
        return False
    if parts.hostname == "localhost":
        return True
    try:
        return ipaddress.ip_address(parts.hostname).is_loopback
    except ValueError:
        return False


def server_metadata():
    """RFC 8414 authorization server metadata, also used to validate registrations."""
    issuer = current_app.config["APP_ROOT_URL"].rstrip("/")
    return {
        "issuer": issuer,
        "authorization_endpoint": f"{issuer}/oauth/authorize",
        "token_endpoint": f"{issuer}/oauth/token",
        "registration_endpoint": f"{issuer}/oauth/register",
        "scopes_supported": current_app.config["OAUTH2_SCOPES_SUPPORTED"],
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "token_endpoint_auth_methods_supported": [
            "none",
            "client_secret_basic",
            "client_secret_post",
        ],
        "code_challenge_methods_supported": ["S256"],
        "service_documentation": f"{issuer}/documentation",
    }


class ClientRegistration(ClientRegistrationEndpoint):
    """Dynamic Client Registration (RFC 7591), which Claude uses to register itself.

    Registration is open (no initial access token), so we only accept
    redirect URIs on an allowlist: Claude's callback and loopback addresses.
    A client registered with any other redirect could not receive codes
    anyway, but rejecting it keeps junk out of the table.
    """

    def authenticate_token(self, request):
        # Open registration: any caller may register, limited by the allowlist below
        return True

    def get_server_metadata(self):
        return server_metadata()

    def extract_client_metadata(self, request):
        metadata = super().extract_client_metadata(request)

        allowed = set(current_app.config["OAUTH_ALLOWED_REDIRECT_URIS"])
        redirect_uris = metadata.get("redirect_uris") or []
        if not redirect_uris:
            raise InvalidRedirectURIError("redirect_uris is required.")
        for uri in redirect_uris:
            if uri not in allowed and not is_loopback_redirect(uri):
                raise InvalidRedirectURIError(f"Redirect URI not allowed: {uri}")

        metadata.setdefault("grant_types", ["authorization_code", "refresh_token"])
        metadata.setdefault("response_types", ["code"])
        # Clients that don't ask for a scope get the only one we have
        metadata.setdefault("scope", DEFAULT_SCOPE)
        return metadata

    def generate_client_secret(self, request):
        # Public clients authenticate with PKCE alone and get no secret
        method = request.payload.data.get(
            "token_endpoint_auth_method", "client_secret_basic"
        )
        if method == "none":
            return None
        return super().generate_client_secret(request)

    def save_client(self, client_info, client_metadata, request):
        client = OAuth2Client(**client_info)
        client.set_client_metadata(client_metadata)
        db.session.add(client)
        db.session.commit()
        return client


def init_oauth_server(app):
    """Attach the authorization server and its grants to the Flask app."""
    authorization.init_app(app)

    # create_app() can run more than once in one process (the tests do this),
    # but the grants only need registering on the shared server object once
    if getattr(authorization, "_mls_grants_registered", False):
        return
    authorization._mls_grants_registered = True
    authorization.register_grant(AuthorizationCodeGrant, [CodeChallenge(required=True)])
    authorization.register_grant(RefreshTokenGrant)
    authorization.register_endpoint(ClientRegistration)
