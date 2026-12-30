"""OIDC SSO: authorization-code flow, group mapping, linking, require-SSO (#140)."""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi.testclient import TestClient

from opengateway.config import get_settings
from opengateway.main import app

ROOT = {"Authorization": "Bearer sk-root-change-me"}

# Fixed test-only RSA key (2048-bit) for RS256 id_token signing/verification.
_N_B64 = (
    "xOiXyOfK2T3WYdIuVwtehPpMGuCS6aF29JrYgc8-FP8Gmw06WNS0FHqq6Ct2-nRlG10z1A3gaRgdrugUPFfLv"
    "lMTadHzCMjSpqgO2EuWXJW-zzkXnei_HAzijyFhFTfutdqH0jDoiQCmVEpGJFMskBZYEi6VPKQpaPIa930hZJ"
    "myVWp5eoGL_W-TUuxrwjO3W7-ajml0BFzUVfMH5QevjgQI1sx-Edmxj39SBpxyW4V4V8kFizB6MLFGDy56zwe"
    "5kRTW8vCA8heU7a2_1IBWWdIroAzvcQEZIKLUFEt5kuk0f7OM_vX4zGh_ifa0XWIld35VYzV75xS09dtLhbS_6w"
)
_E_B64 = "AQAB"
_D_B64 = (
    "avlBnK_wj9z8XuBktH1EuFGSjvd6WNqTWYfWH4-LVrTFze59yEymGIob103lsWMSmq8jvQxc4jtrxN3oQHAiD"
    "B_t6AtbUWZoqomapv9JjLr9km6d2ffb-000uDWWHITqdnlmWFahvexQcHJ5cLqO9yhsaFROV0eIB6-f3txoC9JO"
    "ICFPUZJzKeHLWwOt_tLBrH3GSMF48JXbTKyNe7jm5U2jkfhABRwF6_b1Ije47wpURzpLmiB04__nRRnVyY8P9L"
    "-CpXbZch-UKYT_KTMVLqipUOa-V33_oaWg9KzgFxzlpPce6HEYYMUvBuGig2u7H0zZPPze45OBAJBmT5tPAQ"
)


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _b64_int(value: str) -> int:
    return int.from_bytes(base64.urlsafe_b64decode(value + "=" * (-len(value) % 4)), "big")


_N = _b64_int(_N_B64)
_E = _b64_int(_E_B64)
_D = _b64_int(_D_B64)


def _sign_jwt(claims: dict[str, Any]) -> str:
    header = {"alg": "RS256", "typ": "JWT", "kid": "test-key"}
    signing_input = (
        _b64(json.dumps(header, separators=(",", ":")).encode())
        + "."
        + _b64(json.dumps(claims, separators=(",", ":")).encode())
    ).encode()
    digest = hashlib.sha256(signing_input).digest()
    prefix = bytes.fromhex("3031300d060960864801650304020105000420")
    key_size = (_N.bit_length() + 7) // 8
    em = (
        b"\x00\x01"
        + b"\xff" * (key_size - len(prefix) - len(digest) - 3)
        + b"\x00"
        + prefix
        + digest
    )
    sig = pow(int.from_bytes(em, "big"), _D, _N).to_bytes(key_size, "big")
    return f"{signing_input.decode()}.{_b64(sig)}"


class _IdP:
    def __init__(self) -> None:
        self.codes: dict[str, dict[str, Any]] = {}
        self.claims: dict[str, Any] = {
            "sub": "subject-123",
            "email": "alice@example.com",
            "email_verified": True,
            "name": "Alice Example",
            "groups": ["engineering"],
        }
        self.token_status = 200
        self.authorize_requests: list[dict[str, Any]] = []
        self.token_requests: list[dict[str, str]] = []
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.issuer = f"{self.base}/issuer"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        idp = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args: Any) -> None:
                return

            def _json(self, status: int, body: dict[str, Any]) -> None:
                raw = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:
                parsed = urlparse(self.path)
                if parsed.path == "/issuer/.well-known/openid-configuration":
                    self._json(
                        200,
                        {
                            "issuer": idp.issuer,
                            "authorization_endpoint": f"{idp.base}/authorize",
                            "token_endpoint": f"{idp.base}/token",
                            "jwks_uri": f"{idp.base}/jwks",
                            "userinfo_endpoint": f"{idp.base}/userinfo",
                        },
                    )
                    return
                if parsed.path == "/jwks":
                    self._json(
                        200,
                        {
                            "keys": [
                                {
                                    "kty": "RSA",
                                    "kid": "test-key",
                                    "use": "sig",
                                    "alg": "RS256",
                                    "n": _N_B64,
                                    "e": _E_B64,
                                }
                            ]
                        },
                    )
                    return
                if parsed.path == "/authorize":
                    query = {key: values[0] for key, values in parse_qs(parsed.query).items()}
                    idp.authorize_requests.append(query)
                    code = secrets.token_urlsafe(12)
                    idp.codes[code] = {
                        "nonce": query.get("nonce"),
                        "challenge": query.get("code_challenge"),
                        "redirect_uri": query.get("redirect_uri"),
                        "client_id": query.get("client_id"),
                    }
                    location = f"{query['redirect_uri']}?code={code}&state={query.get('state', '')}"
                    self.send_response(302)
                    self.send_header("Location", location)
                    self.end_headers()
                    return
                if parsed.path == "/userinfo":
                    self._json(200, {})
                    return
                self._json(404, {"error": "not_found"})

            def do_POST(self) -> None:
                parsed = urlparse(self.path)
                if parsed.path != "/token":
                    self._json(404, {"error": "not_found"})
                    return
                length = int(self.headers.get("Content-Length", "0"))
                form = {
                    key: values[0]
                    for key, values in parse_qs(self.rfile.read(length).decode()).items()
                }
                idp.token_requests.append(form)
                if idp.token_status != 200:
                    self._json(idp.token_status, {"error": "invalid_grant"})
                    return
                pending = idp.codes.pop(str(form.get("code")), None)
                if pending is None:
                    self._json(400, {"error": "invalid_grant"})
                    return
                if (
                    form.get("client_id") != "og-client"
                    or form.get("client_secret") != "og-secret"
                    or form.get("redirect_uri") != pending["redirect_uri"]
                ):
                    self._json(401, {"error": "invalid_client"})
                    return
                expected_challenge = _b64(
                    hashlib.sha256(str(form.get("code_verifier", "")).encode()).digest()
                )
                if expected_challenge != pending["challenge"]:
                    self._json(400, {"error": "invalid_grant", "detail": "pkce"})
                    return
                now = int(time.time())
                claims = {
                    **idp.claims,
                    "iss": idp.issuer,
                    "aud": "og-client",
                    "iat": now,
                    "exp": now + 3600,
                    "nonce": pending["nonce"],
                }
                self._json(
                    200,
                    {
                        "access_token": "stub-access-token",
                        "token_type": "Bearer",
                        "expires_in": 3600,
                        "id_token": _sign_jwt(claims),
                    },
                )

        return Handler


@pytest.fixture
def idp() -> Iterator[_IdP]:
    server = _IdP()
    try:
        yield server
    finally:
        server.close()


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


def _configure_idp(monkeypatch: pytest.MonkeyPatch, idp: _IdP, **extra: str) -> None:
    env = {
        "OUTBOUND_ALLOW_PRIVATE_NETWORKS": "1",
        "SSO_ISSUER": idp.issuer,
        "SSO_CLIENT_ID": "og-client",
        "SSO_CLIENT_SECRET": "og-secret",
        "SSO_REDIRECT_URI": "http://testserver/admin/v1/sso/callback",
        "SSO_PRESET": "generic",
        "SSO_GROUP_ROLE_MAP_JSON": json.dumps({"engineering": "viewer"}),
    }
    env.update(extra)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()


def _attempt_login(client: TestClient, idp: _IdP) -> httpx.Response:
    start = client.get("/admin/v1/sso/login", follow_redirects=False)
    assert start.status_code == 302, start.text
    auth_url = start.headers["location"]
    assert auth_url.startswith(f"{idp.base}/authorize?")
    idp_response = httpx.get(auth_url, follow_redirects=False)
    assert idp_response.status_code == 302
    callback_url = urlparse(idp_response.headers["location"])
    return client.get(f"{callback_url.path}?{callback_url.query}")


def _login(client: TestClient, idp: _IdP) -> dict[str, Any]:
    callback = _attempt_login(client, idp)
    assert callback.status_code == 200, callback.text
    return callback.json()


def _session(client: TestClient) -> dict[str, str]:
    response = client.post("/admin/v1/sessions", json={}, headers=ROOT)
    assert response.status_code == 201, response.text
    return {"Authorization": f"Bearer {response.json()['session_token']}"}


def test_oidc_login_creates_user_maps_groups_and_rejects_state_replay(
    client: TestClient, idp: _IdP, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = client.post(
        "/admin/v1/workspaces", json={"slug": "sso-ws", "name": "SSO WS"}, headers=ROOT
    ).json()["workspace"]
    mapping = {
        "engineering": {"org_role": "viewer"},
        "platform": {"workspace_role": "developer", "workspace_id": workspace["id"]},
    }
    _configure_idp(monkeypatch, idp, SSO_GROUP_ROLE_MAP_JSON=json.dumps(mapping))
    idp.claims["groups"] = ["engineering", "platform"]
    result = _login(client, idp)
    token = result["session_token"]
    assert result["user"]["email"] == "alice@example.com"
    assert result["user"]["groups"] == ["engineering", "platform"]
    assert result["org_roles"] == ["viewer"]
    assert result["workspace_roles"][workspace["id"]] == ["workspace_developer"]
    assert result["identity"]["issuer"] == idp.issuer
    assert idp.authorize_requests[-1]["code_challenge_method"] == "S256"
    assert idp.authorize_requests[-1]["nonce"]
    assert idp.token_requests[-1]["grant_type"] == "authorization_code"
    assert idp.token_requests[-1]["code_verifier"]

    headers = {"Authorization": f"Bearer {token}"}
    assert client.get("/admin/v1/workspaces", headers=headers).status_code == 200
    assert (
        client.post(
            "/admin/v1/workspaces", json={"slug": "nope", "name": "Nope"}, headers=headers
        ).status_code
        == 403
    )

    # The authorization state is single-use.
    start = client.get("/admin/v1/sso/login", follow_redirects=False)
    idp_response = httpx.get(start.headers["location"], follow_redirects=False)
    callback_url = urlparse(idp_response.headers["location"])
    first = client.get(f"{callback_url.path}?{callback_url.query}")
    assert first.status_code == 200
    second = client.get(f"{callback_url.path}?{callback_url.query}")
    assert second.status_code == 400
    assert second.json()["error"]["code"] == "invalid_request"

    # Group changes reconcile SSO-sourced roles but keep manual roles.
    idp.claims["groups"] = ["engineering"]
    relogin = _login(client, idp)
    assert relogin["org_roles"] == ["viewer"]
    assert workspace["id"] not in relogin["workspace_roles"]
    identities = client.get("/admin/v1/sso/identities", headers=ROOT).json()["identities"]
    assert len(identities) == 1


def test_oidc_account_linking_verified_email_and_unverified_rejection(
    client: TestClient, idp: _IdP, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure_idp(monkeypatch, idp)
    existing = client.post(
        "/admin/v1/users",
        json={"email": "alice@example.com", "name": "Existing Alice"},
        headers=ROOT,
    ).json()["user"]
    linked = _login(client, idp)
    assert linked["user"]["id"] == existing["id"]
    assert linked["identity"]["linked_via"] == "verified_email"
    assert linked["org_roles"] == ["viewer"]

    # A different subject reusing the email without verification is rejected.
    idp.claims["sub"] = "subject-other"
    idp.claims["email_verified"] = False
    failed = _attempt_login(client, idp)
    assert failed.status_code == 400
    assert failed.json()["error"]["code"] == "invalid_request"

    # Account linking disabled refuses linking even for verified email.
    idp.claims["sub"] = "subject-third"
    idp.claims["email_verified"] = True
    _configure_idp(monkeypatch, idp, SSO_ACCOUNT_LINKING="disabled")
    refused = _attempt_login(client, idp)
    assert refused.status_code == 409
    assert refused.json()["error"]["code"] == "email_taken"


def test_oidc_allowed_domain_and_provider_error(
    client: TestClient, idp: _IdP, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure_idp(monkeypatch, idp, SSO_ALLOWED_EMAIL_DOMAINS="corp.example")
    denied = _attempt_login(client, idp)
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "permission_denied"

    idp.claims["email"] = "alice@corp.example"
    idp.token_status = 500
    failed = _attempt_login(client, idp)
    assert failed.status_code == 400
    assert failed.json()["error"]["code"] == "invalid_request"

    # Public config reports no client secret.
    config = client.get("/admin/v1/sso/config")
    assert config.status_code == 200
    assert config.json()["client_secret_configured"] is True
    assert "og-secret" not in config.text
    assert config.json()["presets"]["entra"]["issuer_template"]
    assert config.json()["presets"]["okta"]["issuer_template"]


def test_require_sso_confirmation_and_break_glass_recovery(
    client: TestClient, idp: _IdP, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure_idp(monkeypatch, idp)
    session = _session(client)
    # ROOT is not a dashboard session for sensitive sign-in settings.
    no_session = client.put("/admin/v1/sso/settings", json={"require_sso": True}, headers=ROOT)
    assert no_session.status_code == 403
    assert no_session.json()["error"]["code"] == "session_required"

    first = client.put("/admin/v1/sso/settings", json={"require_sso": True}, headers=session)
    assert first.status_code == 409
    assert first.json()["error"]["code"] == "review_required"
    digest = first.json()["digest"]
    applied = client.put(
        "/admin/v1/sso/settings",
        json={"require_sso": True, "acknowledge": digest},
        headers=session,
    )
    assert applied.status_code == 200, applied.text
    assert applied.json()["settings"]["require_sso"] is True

    blocked = client.post("/admin/v1/sessions", json={}, headers=ROOT)
    assert blocked.status_code == 403
    assert blocked.json()["error"]["code"] == "sso_required"

    # SSO login still works with require-SSO enabled.
    assert _login(client, idp)["session_token"].startswith("sess_")

    bad_recovery = client.post(
        "/admin/v1/sso/recovery", json={"reason": "lost IdP", "confirm": "nope"}, headers=ROOT
    )
    assert bad_recovery.status_code == 400
    recovery = client.post(
        "/admin/v1/sso/recovery",
        json={"reason": "lost IdP", "confirm": "break-glass"},
        headers=ROOT,
    )
    assert recovery.status_code == 201, recovery.text
    assert recovery.json()["recovery"] is True
    recovery_headers = {"Authorization": f"Bearer {recovery.json()['session_token']}"}
    assert client.get("/admin/v1/sso/settings", headers=recovery_headers).status_code == 200
    events = client.get("/admin/v1/audit-events?action=sso.recovery", headers=ROOT).json()
    assert events["events"][0]["details"]["reason"] == "lost IdP"

    # Group map changes also require confirmation and validate workspaces.
    bad_map = client.put(
        "/admin/v1/sso/settings",
        json={
            "group_role_map": {"ops": {"workspace_role": "developer", "workspace_id": "ws_missing"}}
        },
        headers=session,
    )
    assert bad_map.status_code == 400
    change = client.put(
        "/admin/v1/sso/settings",
        json={"group_role_map": {"engineering": "member"}},
        headers=session,
    )
    assert change.status_code == 409
    confirmed = client.put(
        "/admin/v1/sso/settings",
        json={"group_role_map": {"engineering": "member"}, "acknowledge": change.json()["digest"]},
        headers=session,
    )
    assert confirmed.status_code == 200
    assert confirmed.json()["settings"]["group_role_map"] == {"engineering": {"org_role": "member"}}


def test_sso_rejects_redirect_uri_override_and_requires_state_cookie(
    client: TestClient, idp: _IdP, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure_idp(monkeypatch, idp)
    from opengateway.control_plane.service import ControlPlaneService

    service = ControlPlaneService()
    before = len(service._load().get("sso_auth_requests", {}))
    rejected = client.get(
        "/admin/v1/sso/login",
        params={"redirect_uri": "https://evil.example/cb"},
        follow_redirects=False,
    )
    assert rejected.status_code == 400
    assert rejected.json()["error"]["code"] == "invalid_request"
    assert len(service._load().get("sso_auth_requests", {})) == before

    # Start a legitimate login, follow the IdP, then complete the callback
    # from a browser/client that does not hold the state cookie.
    start = client.get("/admin/v1/sso/login", follow_redirects=False)
    assert start.status_code == 302
    assert "og_sso_state=" in start.headers.get("set-cookie", "")
    assert "HttpOnly" in start.headers.get("set-cookie", "")
    idp_response = httpx.get(start.headers["location"], follow_redirects=False)
    callback_url = urlparse(idp_response.headers["location"])
    cookie_less = TestClient(app)
    missing_cookie = cookie_less.get(f"{callback_url.path}?{callback_url.query}")
    assert missing_cookie.status_code == 400
    assert missing_cookie.json()["error"]["code"] == "invalid_request"
    # The rejected callback did not consume the state; the initiating client
    # can still finish, and the state cookie is cleared afterwards.
    completed = client.get(f"{callback_url.path}?{callback_url.query}")
    assert completed.status_code == 200, completed.text
    replay = client.get(f"{callback_url.path}?{callback_url.query}")
    assert replay.status_code == 400


def test_sso_rejects_external_post_login_redirect(
    client: TestClient, idp: _IdP, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure_idp(monkeypatch, idp, SSO_POST_LOGIN_REDIRECT="https://evil.example/phish")
    failed = _attempt_login(client, idp)
    assert failed.status_code == 400
    assert failed.json()["error"]["code"] == "invalid_request"
    assert "same-origin" in failed.json()["error"]["message"]

    _configure_idp(
        monkeypatch,
        idp,
        SSO_POST_LOGIN_REDIRECT="http://testserver/dashboard",
    )
    start = client.get("/admin/v1/sso/login", follow_redirects=False)
    idp_response = httpx.get(start.headers["location"], follow_redirects=False)
    callback_url = urlparse(idp_response.headers["location"])
    callback = client.get(f"{callback_url.path}?{callback_url.query}", follow_redirects=False)
    assert callback.status_code == 302
    assert callback.headers["location"].startswith(
        "http://testserver/dashboard#session_token=sess_"
    )


def test_sso_public_config_hides_org_role_mapping_and_settings_require_org_scope(
    client: TestClient, idp: _IdP, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure_idp(monkeypatch, idp)
    public = client.get("/admin/v1/sso/config").json()
    assert "group_role_map" not in public
    assert "allowed_email_domains" not in public
    owner = _session(client)
    workspace = client.post(
        "/admin/v1/workspaces", json={"slug": "sso-scope", "name": "Scope"}, headers=owner
    ).json()["workspace"]
    invite = client.post(
        "/admin/v1/invites",
        json={
            "email": "ws-viewer@example.com",
            "workspace_id": workspace["id"],
            "workspace_role": "workspace_viewer",
        },
        headers=owner,
    ).json()["invite"]
    accepted = client.post(
        "/dashboard/api/invites/accept", json={"token": invite["token"], "name": "Viewer"}
    )
    assert accepted.status_code == 200, accepted.text
    viewer_headers = {"Authorization": f"Bearer {accepted.json()['session_token']}"}
    for path in (
        "/admin/v1/sso/settings",
        "/admin/v1/sso/identities",
        "/admin/v1/scim-tokens",
        "/admin/v1/disable-holds",
    ):
        denied = client.get(path, headers=viewer_headers)
        assert denied.status_code == 403, (path, denied.text)
