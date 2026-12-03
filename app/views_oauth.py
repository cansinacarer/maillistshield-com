"""OAuth 2.0 routes for the Mail List Shield application.

These are the endpoints that apps like Claude use to get permission to call
the API for a user. See app/oauth_server.py for the overall flow.
"""

import hmac
from urllib.parse import quote, urlsplit

from flask import (
    Blueprint,
    current_app,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)
from flask_login import current_user
from authlib.oauth2 import OAuth2Error

from app import csrf
from app.models import OAuth2Token
from app.oauth_server import authorization, server_metadata
from app.views import limiter

oauth_bp = Blueprint("oauth_bp", __name__)

# The introspection secret must be at least this long, or the endpoint stays off
MIN_INTROSPECTION_SECRET_LENGTH = 32


@oauth_bp.after_request
def deny_framing(response):
    """Stop other sites from embedding the consent page in a frame.

    Otherwise a site could show our page invisibly over its own button and
    trick a logged-in user into clicking Allow (clickjacking).
    """
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Content-Security-Policy"] = "frame-ancestors 'none'"
    return response


@oauth_bp.route("/.well-known/oauth-authorization-server")
def authorization_server_metadata():
    """RFC 8414 metadata: tells clients where our OAuth endpoints are."""
    return jsonify(server_metadata())


@oauth_bp.route("/oauth/register", methods=["POST"])
@csrf.exempt
def register_client():
    """Dynamic Client Registration (RFC 7591), used by Claude on first connect."""
    return authorization.create_endpoint_response("client_registration")


@oauth_bp.route("/oauth/token", methods=["POST"])
@csrf.exempt
def issue_token():
    """Exchange an authorization code or a refresh token for new tokens."""
    return authorization.create_token_response()


def _resource_is_ours():
    """Check the optional RFC 8707 "resource" parameter names our MCP server."""
    resource = request.values.get("resource")
    if not resource:
        return True
    expected = current_app.config["MLS_MCP_RESOURCE_URL"].rstrip("/")
    return resource.rstrip("/") == expected


@oauth_bp.route("/oauth/authorize", methods=["GET", "POST"])
def authorize():
    """Consent page: the logged-in user approves or denies the client's request.

    Users who aren't logged in are sent to the normal login page (password,
    two-factor or Google) and come back here afterwards with all the query
    parameters intact.
    """
    if not current_user.is_authenticated:
        return redirect(url_for("auth_bp.login") + "?next=" + quote(request.full_path))

    if current_user.email_confirmed != 1:
        return redirect(
            url_for("auth_bp.email_confirmation_by_code")
            + "?next="
            + quote(request.full_path)
        )

    # Validates client_id, redirect_uri, scope and the PKCE challenge
    try:
        grant = authorization.get_consent_grant(end_user=current_user)
    except OAuth2Error as error:
        if error.redirect_uri:
            # The redirect URI was valid, so the client gets the error (RFC 6749 4.1.2.1)
            return authorization.handle_error_response(request, error)
        # Unknown client or bad redirect URI: never redirect, show it here instead
        return (
            render_template(
                "public/auth/oauth-consent.html",
                error=error.description or error.error,
                user=current_user,
            ),
            400,
        )

    if not _resource_is_ours():
        error = OAuth2Error(
            error="invalid_target",
            description="The requested resource is not served by this authorization server.",
            state=grant.request.payload.state,
            redirect_uri=grant.redirect_uri,
        )
        return authorization.handle_error_response(request, error)

    if request.method == "GET":
        return render_template(
            "public/auth/oauth-consent.html",
            client_name=grant.client.client_name or "An application",
            redirect_host=urlsplit(grant.redirect_uri).hostname,
            user=current_user,
        )

    # POST: the user clicked Allow or Deny (the form includes a CSRF token)
    grant_user = current_user if request.form.get("decision") == "allow" else None
    return authorization.create_authorization_response(
        grant=grant, grant_user=grant_user
    )


@oauth_bp.route("/oauth/introspect", methods=["POST"])
@limiter.exempt
@csrf.exempt
def introspect():
    """Token introspection (RFC 7662 response shape) for the MCP server.

    The MCP server calls this to check a bearer token before it accepts a
    request, so it can answer 401 and make Claude refresh or sign in again.
    Only callers holding MLS_MCP_INTROSPECTION_SECRET may use it.

    It has no rate limit: behind the proxy every caller shares one IP, so a
    limit would let anyone block the MCP server. Brute-forcing a secret of
    32+ random characters isn't feasible, and the comparison takes constant time.
    """
    secret = current_app.config["MLS_MCP_INTROSPECTION_SECRET"]
    provided = request.headers.get("x-introspection-secret", "")
    if len(secret) < MIN_INTROSPECTION_SECRET_LENGTH or not hmac.compare_digest(
        provided.encode("utf-8"), secret.encode("utf-8")
    ):
        return jsonify({"error": "unauthorized"}), 401

    token_plain = request.form.get("token", "")
    token = OAuth2Token.find_by_access_token(token_plain) if token_plain else None
    if not token or not token.is_access_token_valid():
        return jsonify({"active": False})

    return jsonify(
        {
            "active": True,
            "token_type": "Bearer",
            "scope": token.scope,
            "client_id": token.client_id,
            "sub": str(token.user_id),
            "exp": token.issued_at + token.expires_in,
            "iat": token.issued_at,
            "aud": current_app.config["MLS_MCP_RESOURCE_URL"],
        }
    )
