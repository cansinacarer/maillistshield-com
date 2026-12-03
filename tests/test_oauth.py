"""Tests for the OAuth 2.0 authorization server used by apps like Claude.

They walk through the same steps Claude takes: discover the endpoints,
register as a client, send the user to the consent page, exchange the code
(with PKCE) for tokens, call the API, and refresh.
"""

import base64
import hashlib
import html
import re
import secrets
import uuid
from datetime import datetime, timezone
from urllib.parse import parse_qs, quote, unquote, urlsplit

import pytest

from app import db

# app.models and the views can only be imported once an app exists (the
# Users model reads config at import time), so tests import them inside.

CLAUDE_CALLBACK = "https://claude.ai/api/mcp/auth_callback"
MCP_RESOURCE = "https://mcp.maillistshield.com/mcp"
INTROSPECTION_SECRET = "test-introspection-secret-0123456789"


@pytest.fixture
def oauth_app(app_instance, monkeypatch):
    """App configured for OAuth tests, with the email validation worker stubbed."""
    app_instance.testing = True
    app_instance.config["WTF_CSRF_ENABLED"] = False
    app_instance.config["MLS_MCP_INTROSPECTION_SECRET"] = INTROSPECTION_SECRET
    monkeypatch.setattr(
        "app.views_api.validate_email",
        lambda email: {"email": email, "status": "valid", "status_detail": "ok"},
    )
    return app_instance


@pytest.fixture
def web(oauth_app):
    with oauth_app.test_client() as client:
        yield client


def make_user(app, email_confirmed=1, credits=10):
    from app.models import Users

    with app.app_context():
        user = Users(
            email=f"{uuid.uuid4().hex[:12]}@example.com",
            password="unused",
            tier_id=1,
            firstName="Test",
            lastName="User",
            newsletter=0,
            member_since=datetime.now(timezone.utc).replace(tzinfo=None),
            last_login=datetime.now(timezone.utc).replace(tzinfo=None),
            email_confirmation_code="123456",
        )
        user.email_confirmed = email_confirmed
        user.credits = credits
        db.session.add(user)
        db.session.commit()
        return user.id


def log_in(client, user_id):
    with client.session_transaction() as session:
        session["_user_id"] = str(user_id)
        session["_fresh"] = True


def register_claude(client, redirect_uri=CLAUDE_CALLBACK):
    return client.post(
        "/oauth/register",
        json={
            "client_name": "Claude",
            "redirect_uris": [redirect_uri],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
        },
    )


def pkce_pair():
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode()).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    return verifier, challenge


def authorize_path(client_id, challenge, resource=MCP_RESOURCE, state="xyz"):
    return (
        "/oauth/authorize?response_type=code"
        f"&client_id={client_id}"
        f"&redirect_uri={quote(CLAUDE_CALLBACK, safe='')}"
        f"&state={state}&scope=validate"
        f"&code_challenge={challenge}&code_challenge_method=S256"
        f"&resource={quote(resource, safe='')}"
    )


def get_tokens(web, user_id):
    """Run discovery, registration, consent and code exchange; return the token JSON."""
    client_id = register_claude(web).get_json()["client_id"]
    verifier, challenge = pkce_pair()
    log_in(web, user_id)
    approved = web.post(
        authorize_path(client_id, challenge), data={"decision": "allow"}
    )
    code = parse_qs(urlsplit(approved.headers["Location"]).query)["code"][0]
    tokens = web.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": CLAUDE_CALLBACK,
            "client_id": client_id,
            "code_verifier": verifier,
        },
    ).get_json()
    tokens["client_id"] = client_id
    return tokens


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


def test_metadata(web, oauth_app):
    issuer = oauth_app.config["APP_ROOT_URL"].rstrip("/")
    meta = web.get("/.well-known/oauth-authorization-server").get_json()
    assert meta["issuer"] == issuer
    assert meta["registration_endpoint"] == f"{issuer}/oauth/register"
    assert meta["code_challenge_methods_supported"] == ["S256"]
    assert "none" in meta["token_endpoint_auth_methods_supported"]


def test_registration_gives_public_client_without_secret(web):
    response = register_claude(web)
    assert response.status_code == 201
    body = response.get_json()
    assert body["client_id"]
    assert not body.get("client_secret")
    assert body["scope"] == "validate"


def test_registration_accepts_loopback_for_claude_code(web):
    assert register_claude(web, "http://localhost:53682/callback").status_code == 201
    assert register_claude(web, "http://127.0.0.1:41000/callback").status_code == 201


def test_registration_rejects_other_redirects(web):
    response = register_claude(web, "https://evil.example.com/callback")
    assert response.status_code == 400
    assert response.get_json()["error"] == "invalid_redirect_uri"


def test_login_redirect_keeps_full_authorize_url(web, oauth_app):
    client_id = register_claude(web).get_json()["client_id"]
    _, challenge = pkce_pair()
    path = authorize_path(client_id, challenge)

    response = web.get(path)
    assert response.status_code == 302
    location = response.headers["Location"]
    assert location.startswith("/login?next=")
    assert unquote(location.split("next=", 1)[1]) == path

    # The "Sign in with Google" link must carry the same URL, encoded
    login_page = web.get(location).get_data(as_text=True)
    href = html.unescape(re.search(r'href="(/login\?sso=google[^"]*)"', login_page)[1])
    assert unquote(href.split("next=", 1)[1]) == path


def test_full_flow_like_claude(web, oauth_app):
    from app.models import Users

    user_id = make_user(oauth_app, credits=10)
    client_id = register_claude(web).get_json()["client_id"]
    verifier, challenge = pkce_pair()
    log_in(web, user_id)

    consent = web.get(authorize_path(client_id, challenge))
    assert consent.status_code == 200
    page = consent.get_data(as_text=True)
    assert "Claude" in page and "claude.ai" in page

    def new_code():
        approved = web.post(
            authorize_path(client_id, challenge), data={"decision": "allow"}
        )
        assert approved.status_code == 302
        redirect = urlsplit(approved.headers["Location"])
        assert (
            f"{redirect.scheme}://{redirect.netloc}{redirect.path}" == CLAUDE_CALLBACK
        )
        params = parse_qs(redirect.query)
        assert params["state"] == ["xyz"]
        return params["code"][0]

    def exchange(code, **extra):
        data = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": CLAUDE_CALLBACK,
            "client_id": client_id,
            **extra,
        }
        return web.post("/oauth/token", data=data)

    # PKCE: a missing or wrong verifier is refused, and that code is then used up
    assert exchange(new_code()).status_code == 400
    burned = new_code()
    assert exchange(burned, code_verifier="x" * 50).status_code == 400
    assert exchange(burned, code_verifier=verifier).status_code == 400

    code = new_code()
    tokens = exchange(code, code_verifier=verifier)
    assert tokens.status_code == 200
    tokens = tokens.get_json()
    assert tokens["token_type"].lower() == "bearer"
    assert tokens["expires_in"] == 3600
    assert tokens["refresh_token"]

    # The code is single use
    assert exchange(code, code_verifier=verifier).status_code == 400

    # The API accepts the access token like an API key
    balance = web.post(
        "/api/get-credit-balance", headers=bearer(tokens["access_token"])
    )
    assert balance.status_code == 200
    assert balance.get_json()["balance"] == 10

    validated = web.post(
        "/api/validate-email",
        json={"email": "someone@example.com", "single_level_response": True},
        headers=bearer(tokens["access_token"]),
    )
    assert validated.status_code == 200
    assert validated.get_json()["status"] == "valid"
    with oauth_app.app_context():
        assert db.session.get(Users, user_id).credits == 9

    # Refresh rotates both tokens and revokes the old pair
    refreshed = web.post(
        "/oauth/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": tokens["refresh_token"],
            "client_id": client_id,
        },
    )
    assert refreshed.status_code == 200
    new_tokens = refreshed.get_json()
    assert new_tokens["refresh_token"] != tokens["refresh_token"]

    old = web.post("/api/get-credit-balance", headers=bearer(tokens["access_token"]))
    assert old.status_code == 401
    assert old.headers["WWW-Authenticate"] == 'Bearer error="invalid_token"'
    reuse = web.post(
        "/oauth/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": tokens["refresh_token"],
            "client_id": client_id,
        },
    )
    assert reuse.status_code == 400
    assert reuse.get_json()["error"] == "invalid_grant"

    new = web.post(
        "/api/get-credit-balance", headers=bearer(new_tokens["access_token"])
    )
    assert new.status_code == 200


def test_introspection_for_mcp_server(web, oauth_app):
    tokens = get_tokens(web, make_user(oauth_app))
    headers = {"x-introspection-secret": INTROSPECTION_SECRET}

    active = web.post(
        "/oauth/introspect", data={"token": tokens["access_token"]}, headers=headers
    ).get_json()
    assert active["active"] is True
    assert active["scope"] == "validate"
    assert active["client_id"] == tokens["client_id"]

    unknown = web.post("/oauth/introspect", data={"token": "nope"}, headers=headers)
    assert unknown.get_json() == {"active": False}

    no_secret = web.post("/oauth/introspect", data={"token": tokens["access_token"]})
    assert no_secret.status_code == 401


def test_deny_returns_access_denied(web, oauth_app):
    client_id = register_claude(web).get_json()["client_id"]
    _, challenge = pkce_pair()
    log_in(web, make_user(oauth_app))
    denied = web.post(authorize_path(client_id, challenge), data={"decision": "deny"})
    assert denied.status_code == 302
    assert parse_qs(urlsplit(denied.headers["Location"]).query)["error"] == [
        "access_denied"
    ]


def test_unconfirmed_email_is_sent_to_confirm_first(web, oauth_app):
    client_id = register_claude(web).get_json()["client_id"]
    _, challenge = pkce_pair()
    path = authorize_path(client_id, challenge)
    log_in(web, make_user(oauth_app, email_confirmed=0))
    response = web.get(path)
    assert response.status_code == 302
    location = response.headers["Location"]
    assert location.startswith("/email-confirmation?next=")
    assert unquote(location.split("next=", 1)[1]) == path


def test_token_for_another_service_goes_back_as_invalid_target(web, oauth_app):
    client_id = register_claude(web).get_json()["client_id"]
    _, challenge = pkce_pair()
    log_in(web, make_user(oauth_app))
    response = web.get(
        authorize_path(client_id, challenge, resource="https://other.example.com/mcp")
    )
    assert response.status_code == 302
    params = parse_qs(urlsplit(response.headers["Location"]).query)
    assert params["error"] == ["invalid_target"]
    assert params["state"] == ["xyz"]


def test_invalid_scope_goes_back_to_the_client(web, oauth_app):
    client_id = register_claude(web).get_json()["client_id"]
    _, challenge = pkce_pair()
    log_in(web, make_user(oauth_app))
    path = authorize_path(client_id, challenge).replace("scope=validate", "scope=admin")
    response = web.get(path)
    assert response.status_code == 302
    location = response.headers["Location"]
    assert location.startswith(CLAUDE_CALLBACK)
    params = parse_qs(urlsplit(location).query)
    assert params["error"] == ["invalid_scope"]
    assert params["state"] == ["xyz"]


def test_unknown_client_is_shown_an_error_page_not_redirected(web, oauth_app):
    _, challenge = pkce_pair()
    log_in(web, make_user(oauth_app))
    response = web.get(authorize_path("no-such-client", challenge))
    assert response.status_code == 400
    assert "Location" not in response.headers


def test_consent_page_cannot_be_framed(web, oauth_app):
    client_id = register_claude(web).get_json()["client_id"]
    _, challenge = pkce_pair()
    log_in(web, make_user(oauth_app))
    response = web.get(authorize_path(client_id, challenge))
    assert response.status_code == 200
    assert response.headers["X-Frame-Options"] == "DENY"
    assert response.headers["Content-Security-Policy"] == "frame-ancestors 'none'"


def test_refresh_token_expires_when_unused(web, oauth_app):
    from app.models import OAuth2Token

    tokens = get_tokens(web, make_user(oauth_app))
    with oauth_app.app_context():
        row = OAuth2Token.find_by_refresh_token(tokens["refresh_token"])
        row.issued_at -= oauth_app.config["OAUTH2_REFRESH_TOKEN_LIFETIME"] + 1
        db.session.commit()
    response = web.post(
        "/oauth/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": tokens["refresh_token"],
            "client_id": tokens["client_id"],
        },
    )
    assert response.status_code == 400
    assert response.get_json()["error"] == "invalid_grant"


def test_code_and_refresh_token_are_claimed_on_lookup(web, oauth_app):
    """Simulates two simultaneous requests: only the first lookup succeeds."""
    from app.models import OAuth2AuthorizationCode, OAuth2Client, OAuth2Token
    from app.oauth_server import AuthorizationCodeGrant, RefreshTokenGrant

    user_id = make_user(oauth_app)
    tokens = get_tokens(web, user_id)
    with oauth_app.app_context():
        client = OAuth2Client.query.filter_by(client_id=tokens["client_id"]).first()
        db.session.add(
            OAuth2AuthorizationCode(
                code="race-code",
                client_id=client.client_id,
                redirect_uri=CLAUDE_CALLBACK,
                scope="validate",
                user_id=user_id,
            )
        )
        db.session.commit()
        lookup_code = AuthorizationCodeGrant.query_authorization_code
        assert lookup_code(None, "race-code", client) is not None
        assert lookup_code(None, "race-code", client) is None

        lookup_refresh = RefreshTokenGrant.authenticate_refresh_token
        assert lookup_refresh(None, tokens["refresh_token"]) is not None
        assert lookup_refresh(None, tokens["refresh_token"]) is None


def test_introspection_stays_off_with_a_short_secret(web, oauth_app):
    tokens = get_tokens(web, make_user(oauth_app))
    oauth_app.config["MLS_MCP_INTROSPECTION_SECRET"] = "too-short"
    response = web.post(
        "/oauth/introspect",
        data={"token": tokens["access_token"]},
        headers={"x-introspection-secret": "too-short"},
    )
    assert response.status_code == 401


def test_rate_limit_key_is_per_user_only_for_valid_credentials(web, oauth_app):
    from app.views_api import api_rate_limit_key

    user_id = make_user(oauth_app)
    tokens = get_tokens(web, user_id)
    cases = [
        ({"Authorization": f"Bearer {tokens['access_token']}"}, f"user:{user_id}"),
        # Changing an ignored header must not give a fresh bucket
        (
            {
                "Authorization": f"bearer  {tokens['access_token']} ",
                "x-api-key": "anything",
            },
            f"user:{user_id}",
        ),
        # Made-up credentials share the IP's bucket
        ({"Authorization": "Bearer made-up"}, "127.0.0.1"),
        ({"x-api-key": "made-up"}, "127.0.0.1"),
        ({}, "127.0.0.1"),
    ]
    for headers, expected in cases:
        with oauth_app.test_request_context(
            "/api/get-credit-balance", method="POST", headers=headers
        ):
            assert api_rate_limit_key() == expected, headers


def test_resend_link_keeps_next(web, oauth_app):
    log_in(web, make_user(oauth_app, email_confirmed=0))
    target = "/oauth/authorize?client_id=a&state=b"
    page = web.get("/email-confirmation?next=" + quote(target, safe="")).get_data(
        as_text=True
    )
    href = html.unescape(re.search(r'href="(\?resend[^"]*)"', page)[1])
    assert parse_qs(urlsplit(href).query)["next"] == [target]


def test_api_key_still_works(web, oauth_app):
    from app.models import APIKeys, Users
    from app.utilities.helpers import generate_api_key_and_hash

    user_id = make_user(oauth_app)
    with oauth_app.app_context():
        plain, key_hash = generate_api_key_and_hash()
        db.session.add(APIKeys(db.session.get(Users, user_id), key_hash))
        db.session.commit()
    response = web.post("/api/get-credit-balance", headers={"x-api-key": plain})
    assert response.status_code == 200


def test_safe_next_blocks_offsite_redirects(app_instance):
    from app.views_auth import safe_next

    assert (
        safe_next("/oauth/authorize?client_id=a&x=1")
        == "/oauth/authorize?client_id=a&x=1"
    )
    assert safe_next("https://evil.example.com") == "/app"
    assert safe_next("//evil.example.com") == "/app"
    assert safe_next("/\\evil.example.com") == "/app"
    assert safe_next("/\t/evil.example.com") == "/app"
    assert safe_next("/\n/evil.example.com") == "/app"
    assert safe_next("/http://evil.example.com") == "/http://evil.example.com"
    assert safe_next(None) == "/app"
