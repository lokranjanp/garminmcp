"""Security, adversarial input, auth, middleware, and live HTTP smoke tests for Garmin MCP."""

from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
from unittest.mock import Mock

import httpx
import pytest
import uvicorn
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.server.auth.providers.jwt import RSAKeyPair
from mcp.shared.exceptions import McpError

from garmin_mcp import security, server
from garmin_mcp.serializers import redact_sensitive_fields, to_jsonable

VALID_BEARER = "a" * 40
SECONDARY_BEARER = "b" * 40
OIDC_AUDIENCE = "https://garmin-mcp.example.workers.dev"
ALLOWED_REPO = "lokranjanp/garminmcp"


def _make_mocked_manager(display_name: str = "athlete") -> tuple[server.GarminSessionManager, Mock]:
    client = Mock()
    client.oauth1_token = object()
    client.connectapi.return_value = []
    manager = server.GarminSessionManager(remote=True, cache_ttl_seconds=0)
    manager._client = client
    manager._display_name = display_name
    return manager, client


def _call_inproc(mcp_srv, tool_name: str, args: dict):
    async def _run():
        async with Client(mcp_srv) as c:
            res = await c.call_tool(tool_name, args)
            return json.loads(res.content[0].text)

    return asyncio.run(_run())


# ═══════════════════════════════════════════════════════════════════════════
# 1. Input Validation, Path Traversal, Bounds & Error Sanitization
# ═══════════════════════════════════════════════════════════════════════════


def test_path_traversal_blocked_in_activity_details():
    manager, client = _make_mocked_manager()
    mcp_srv = server.create_server(remote=True, session_manager=manager)

    # Non-integer traversal payload must be rejected by strict schema validation
    with pytest.raises(Exception):
        _call_inproc(
            mcp_srv,
            "garmin_activity_details",
            {"activity_id": "../../userprofile-service/socialProfile"},
        )

    # Zero, negative, and boolean values must be rejected
    for bad_id in (0, -1, -99999):
        res = _call_inproc(mcp_srv, "garmin_activity_details", {"activity_id": bad_id})
        assert res["code"] == "invalid_input"

    assert client.connectapi.call_count == 0


def test_path_traversal_blocked_in_date_parameters():
    manager, client = _make_mocked_manager()
    mcp_srv = server.create_server(remote=True, session_manager=manager)

    bad_dates = [
        "../../userprofile-service/socialProfile",
        "2026-02-01/../../etc/passwd",
        "https://attacker.example/steal",
        "2026-02-01?foo=bar",
        "2026-02-31",
        "2026-2-1",
        " 2026-02-01 ",
    ]
    for bad in bad_dates:
        r1 = _call_inproc(
            mcp_srv, "garmin_data", {"data_type": "body_battery_events", "day": bad}
        )
        assert r1["code"] == "invalid_input", f"Expected invalid_input for body_battery day={bad!r}"

        r2 = _call_inproc(mcp_srv, "garmin_daily_summary", {"day": bad})
        assert r2["code"] == "invalid_input", f"Expected invalid_input for daily_summary day={bad!r}"

        r3 = _call_inproc(mcp_srv, "garmin_resting_heart_rate", {"end_date": bad})
        assert r3["code"] == "invalid_input", f"Expected invalid_input for rhr end_date={bad!r}"

        r4 = _call_inproc(mcp_srv, "garmin_metric", {"metric": "steps", "end_date": bad})
        assert r4["code"] == "invalid_input", f"Expected invalid_input for metric end_date={bad!r}"

        r5 = _call_inproc(mcp_srv, "garmin_summary_report", {"period": "weekly", "end_date": bad})
        assert r5["code"] == "invalid_input", f"Expected invalid_input for summary end_date={bad!r}"

    assert client.connectapi.call_count == 0


def test_display_name_is_url_encoded_in_paths():
    manager, client = _make_mocked_manager(display_name="user/../evil?x=1")
    client.connectapi.return_value = {"restingHeartRate": 52}
    mcp_srv = server.create_server(remote=True, session_manager=manager)

    res = _call_inproc(mcp_srv, "garmin_daily_summary", {"day": "2026-02-01"})
    assert res == {"restingHeartRate": 52}
    client.connectapi.assert_called_once_with(
        "/usersummary-service/usersummary/daily/user%2F..%2Fevil%3Fx%3D1",
        params={"calendarDate": "2026-02-01"},
    )


def test_numeric_bounds_and_period_allowlist_enforced():
    manager, client = _make_mocked_manager()
    mcp_srv = server.create_server(remote=True, session_manager=manager)

    assert _call_inproc(mcp_srv, "garmin_metric", {"metric": "steps", "count": 0})["code"] == "invalid_input"
    assert _call_inproc(mcp_srv, "garmin_metric", {"metric": "steps", "count": 91})["code"] == "invalid_input"
    assert _call_inproc(mcp_srv, "garmin_data", {"data_type": "sleep", "days": 0})["code"] == "invalid_input"
    assert _call_inproc(mcp_srv, "garmin_data", {"data_type": "sleep", "days": 31})["code"] == "invalid_input"
    assert _call_inproc(mcp_srv, "garmin_activities", {"start": -1})["code"] == "invalid_input"
    assert _call_inproc(mcp_srv, "garmin_activities", {"limit": 0})["code"] == "invalid_input"
    assert _call_inproc(mcp_srv, "garmin_activities", {"limit": 101})["code"] == "invalid_input"
    assert _call_inproc(mcp_srv, "garmin_resting_heart_rate", {"days": 0})["code"] == "invalid_input"
    assert _call_inproc(mcp_srv, "garmin_resting_heart_rate", {"days": 91})["code"] == "invalid_input"
    assert _call_inproc(mcp_srv, "garmin_summary_report", {"period": "yearly"})["code"] == "invalid_input"
    assert client.connectapi.call_count == 0


def test_upstream_errors_are_sanitized_and_never_leak_tokens_or_urls():
    manager, client = _make_mocked_manager()
    secret_leak = "Bearer eyJSECRET_TOKEN_XYZ https://internal.example/path /etc/secret"
    client.connectapi.side_effect = RuntimeError(secret_leak)
    mcp_srv = server.create_server(remote=True, session_manager=manager)

    res = _call_inproc(mcp_srv, "garmin_activities", {"start": 0, "limit": 5})
    assert res["code"] == "upstream_error"
    assert "SECRET_TOKEN" not in json.dumps(res)
    assert "internal.example" not in json.dumps(res)
    assert "/etc/secret" not in json.dumps(res)


def test_pii_redaction_and_depth_guard():
    payload = {
        "activityId": 1,
        "startLatitude": 12.97,
        "startLongitude": 77.59,
        "endLatitude": 12.98,
        "endLongitude": 77.60,
        "locationName": "Home",
        "geoPolylineDTO": {"polyline": [[12.97, 77.59]]},
        "nested": {
            "email": "user@example.com",
            "serialNumber": "SN-1234",
            "oauth2_token": "secret",
            "safeMetric": 42,
        },
    }
    redacted = redact_sensitive_fields(payload, enabled=True)
    assert redacted == {"activityId": 1, "nested": {"safeMetric": 42}}

    # Recursion depth guard should not raise RecursionError
    deep: dict = {}
    cur = deep
    for _ in range(50):
        cur["child"] = {}
        cur = cur["child"]
    result = to_jsonable(deep)
    assert "<max-depth-exceeded>" in json.dumps(result)


def test_remote_session_manager_blocks_password_login_by_default(monkeypatch, tmp_path):
    monkeypatch.setenv("GARMIN_EMAIL", "user@example.com")
    monkeypatch.setenv("GARMIN_PASSWORD", "supersecret")
    monkeypatch.delenv("GARTH_TOKEN", raising=False)
    monkeypatch.delenv("GARTH_HOME", raising=False)
    monkeypatch.setenv("GARTH_SESSION_PATH", str(tmp_path / "missing"))
    monkeypatch.delenv("GARMIN_ALLOW_PASSWORD_LOGIN", raising=False)

    manager = server.GarminSessionManager(remote=True)
    with pytest.raises(server.GarminAuthError):
        manager.ensure_client()


# ═══════════════════════════════════════════════════════════════════════════
# 2. Fail-Closed Auth Configuration & Verifiers
# ═══════════════════════════════════════════════════════════════════════════


def test_create_http_app_fails_closed_without_auth():
    with pytest.raises(ValueError, match="MCP_AUTH_MODE"):
        server.create_http_app(env={})

    with pytest.raises(ValueError, match="too short"):
        server.create_http_app(env={"MCP_AUTH_MODE": "bearer", "MCP_BEARER_TOKEN": "short"})

    with pytest.raises(ValueError, match="MCP_OIDC_AUDIENCE"):
        server.create_http_app(
            env={"MCP_AUTH_MODE": "github_oidc", "GITHUB_ALLOWED_REPOS": ALLOWED_REPO}
        )

    with pytest.raises(ValueError, match="GITHUB_ALLOWED_REPOS"):
        server.create_http_app(
            env={"MCP_AUTH_MODE": "github_oidc", "MCP_OIDC_AUDIENCE": OIDC_AUDIENCE}
        )


def test_github_oidc_verifier_strict_claims():
    keypair = RSAKeyPair.generate()
    verifier = security.GitHubOIDCVerifier(
        audience=OIDC_AUDIENCE,
        allowed_repositories=[ALLOWED_REPO],
        public_key=keypair.public_key,
        allowed_refs=["refs/heads/main"],
        allowed_environments=["production"],
        allowed_workflow_refs=[f"{ALLOWED_REPO}/.github/workflows/agent.yml@refs/heads/main"],
        allowed_owners=["lokranjanp"],
    )

    base_claims = {
        "repository": ALLOWED_REPO,
        "repository_owner": "lokranjanp",
        "ref": "refs/heads/main",
        "environment": "production",
        "job_workflow_ref": f"{ALLOWED_REPO}/.github/workflows/agent.yml@refs/heads/main",
        "nbf": int(time.time()) - 10,
    }

    valid_jwt = keypair.create_token(
        subject="repo:lokranjanp/garminmcp:ref:refs/heads/main",
        issuer=security.GITHUB_OIDC_ISSUER,
        audience=OIDC_AUDIENCE,
        expires_in_seconds=300,
        additional_claims=base_claims,
    )
    assert asyncio.run(verifier.verify_token(valid_jwt)) is not None

    # Wrong signature (different RSA key)
    attacker_key = RSAKeyPair.generate()
    forged_jwt = attacker_key.create_token(
        issuer=security.GITHUB_OIDC_ISSUER,
        audience=OIDC_AUDIENCE,
        expires_in_seconds=300,
        additional_claims=base_claims,
    )
    assert asyncio.run(verifier.verify_token(forged_jwt)) is None

    # Expired token
    expired_jwt = keypair.create_token(
        issuer=security.GITHUB_OIDC_ISSUER,
        audience=OIDC_AUDIENCE,
        expires_in_seconds=-60,
        additional_claims=base_claims,
    )
    assert asyncio.run(verifier.verify_token(expired_jwt)) is None

    # Wrong issuer
    wrong_iss = keypair.create_token(
        issuer="https://evil.example.com",
        audience=OIDC_AUDIENCE,
        expires_in_seconds=300,
        additional_claims=base_claims,
    )
    assert asyncio.run(verifier.verify_token(wrong_iss)) is None

    # Wrong audience
    wrong_aud = keypair.create_token(
        issuer=security.GITHUB_OIDC_ISSUER,
        audience="https://other-service.example",
        expires_in_seconds=300,
        additional_claims=base_claims,
    )
    assert asyncio.run(verifier.verify_token(wrong_aud)) is None

    # Future nbf (beyond clock skew)
    future_nbf = keypair.create_token(
        issuer=security.GITHUB_OIDC_ISSUER,
        audience=OIDC_AUDIENCE,
        expires_in_seconds=600,
        additional_claims={**base_claims, "nbf": int(time.time()) + 300},
    )
    assert asyncio.run(verifier.verify_token(future_nbf)) is None

    # Wrong repository (e.g. fork / attacker repo)
    wrong_repo = keypair.create_token(
        issuer=security.GITHUB_OIDC_ISSUER,
        audience=OIDC_AUDIENCE,
        expires_in_seconds=300,
        additional_claims={**base_claims, "repository": "attacker/garminmcp"},
    )
    assert asyncio.run(verifier.verify_token(wrong_repo)) is None

    # Wrong ref (feature branch / PR)
    wrong_ref = keypair.create_token(
        issuer=security.GITHUB_OIDC_ISSUER,
        audience=OIDC_AUDIENCE,
        expires_in_seconds=300,
        additional_claims={**base_claims, "ref": "refs/pull/42/merge"},
    )
    assert asyncio.run(verifier.verify_token(wrong_ref)) is None

    # Wrong environment
    wrong_env = keypair.create_token(
        issuer=security.GITHUB_OIDC_ISSUER,
        audience=OIDC_AUDIENCE,
        expires_in_seconds=300,
        additional_claims={**base_claims, "environment": "staging"},
    )
    assert asyncio.run(verifier.verify_token(wrong_env)) is None

    # Wrong workflow ref
    wrong_wf = keypair.create_token(
        issuer=security.GITHUB_OIDC_ISSUER,
        audience=OIDC_AUDIENCE,
        expires_in_seconds=300,
        additional_claims={
            **base_claims,
            "job_workflow_ref": f"{ALLOWED_REPO}/.github/workflows/other.yml@refs/heads/main",
        },
    )
    assert asyncio.run(verifier.verify_token(wrong_wf)) is None


# ═══════════════════════════════════════════════════════════════════════════
# 3. HTTP Security Middleware (Headers, Origin/Host, Body Limit, Rate Limit)
# ═══════════════════════════════════════════════════════════════════════════


def _run_asgi(app, coro_fn):
    async def runner():
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="https://garmin-mcp.example.workers.dev"
            ) as http_client:
                return await coro_fn(http_client)

    return asyncio.run(runner())


def test_http_middleware_security_controls():
    manager, _ = _make_mocked_manager()
    app = server.create_http_app(
        env={
            "MCP_AUTH_MODE": "bearer",
            "MCP_BEARER_TOKEN": VALID_BEARER,
            "MCP_BEARER_TOKEN_SECONDARY": SECONDARY_BEARER,
            "MCP_ALLOWED_HOSTS": "garmin-mcp.example.workers.dev",
            "MCP_ALLOWED_ORIGINS": "https://trusted.example.com",
            "MCP_MAX_BODY_BYTES": "1024",
            "MCP_RATE_LIMIT_REQUESTS": "5",
            "MCP_RATE_LIMIT_WINDOW_SECONDS": "60",
            "TRUST_CLOUDFLARE_HEADERS": "false",
        },
        session_manager=manager,
    )

    async def checks(http_client: httpx.AsyncClient):
        # 1. /healthz works without auth and carries security headers
        h = await http_client.get("/healthz")
        assert h.status_code == 200
        assert h.json() == {"status": "ok"}
        assert h.headers["x-content-type-options"] == "nosniff"
        assert h.headers["x-frame-options"] == "DENY"
        assert h.headers["cache-control"] == "no-store"
        assert h.headers["content-security-policy"] == "default-src 'none'"

        # 2. Disallowed Host rejected with 403 + security headers
        bad_host = await http_client.get("/healthz", headers={"Host": "evil.example.com"})
        assert bad_host.status_code == 403
        assert bad_host.headers["x-frame-options"] == "DENY"

        # 3. Disallowed Origin rejected with 403
        bad_origin = await http_client.post(
            "/mcp",
            headers={
                "Authorization": f"Bearer {VALID_BEARER}",
                "Origin": "https://evil-browser-site.example",
            },
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        )
        assert bad_origin.status_code == 403

        # 4. Oversized body rejected with 413 (before auth/MCP processing)
        oversized = await http_client.post(
            "/mcp",
            headers={"Authorization": f"Bearer {VALID_BEARER}"},
            content=b"x" * 2048,
        )
        assert oversized.status_code == 413

        # 5. Missing/invalid bearer token rejected with 401
        no_auth = await http_client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
        assert no_auth.status_code == 401
        assert no_auth.headers["x-content-type-options"] == "nosniff"

        bad_auth = await http_client.post(
            "/mcp",
            headers={"Authorization": "Bearer " + ("z" * 40)},
            json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
        )
        assert bad_auth.status_code == 401

        # 6. Rate limiting triggers 429 and ignores spoofed CF-Connecting-IP when untrusted
        # (We already consumed 3 requests against /mcp above: oversized, no_auth, bad_auth)
        r4 = await http_client.post(
            "/mcp", headers={"CF-Connecting-IP": "1.1.1.1"}, json={"jsonrpc": "2.0", "id": 1}
        )
        r5 = await http_client.post(
            "/mcp", headers={"CF-Connecting-IP": "2.2.2.2"}, json={"jsonrpc": "2.0", "id": 1}
        )
        r6 = await http_client.post(
            "/mcp", headers={"CF-Connecting-IP": "3.3.3.3"}, json={"jsonrpc": "2.0", "id": 1}
        )
        assert r4.status_code == 401
        assert r5.status_code == 401
        assert r6.status_code == 429
        assert "retry-after" in r6.headers

    _run_asgi(app, checks)


# ═══════════════════════════════════════════════════════════════════════════
# 4. Live TCP Streamable HTTP End-to-End Smoke Tests (OIDC + Bearer)
# ═══════════════════════════════════════════════════════════════════════════


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_live_streamable_http_smoke_oidc_and_bearer():
    keypair = RSAKeyPair.generate()
    manager, mock_garth = _make_mocked_manager(display_name="athlete")
    mock_garth.connectapi.return_value = [
        {
            "activityId": 777,
            "activityName": "Tempo Run",
            "startLatitude": 12.34,
            "startLongitude": 56.78,
        }
    ]

    app = server.create_http_app(
        env={
            "MCP_AUTH_MODE": "both",
            "MCP_BEARER_TOKEN": VALID_BEARER,
            "MCP_OIDC_AUDIENCE": OIDC_AUDIENCE,
            "MCP_OIDC_PUBLIC_KEY": keypair.public_key,
            "GITHUB_ALLOWED_REPOS": ALLOWED_REPO,
            "GITHUB_ALLOWED_REFS": "refs/heads/main",
            "MCP_RATE_LIMIT_REQUESTS": "100",
        },
        session_manager=manager,
    )

    port = _free_port()
    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=port,
        log_level="error",
        access_log=False,
        server_header=False,
    )
    uv_server = uvicorn.Server(config)
    thread = threading.Thread(target=uv_server.run, daemon=True)
    thread.start()

    base_url = f"http://127.0.0.1:{port}"
    deadline = time.time() + 10
    while time.time() < deadline:
        try:
            r = httpx.get(f"{base_url}/healthz", timeout=1.0)
            if r.status_code == 200:
                break
        except Exception:
            time.sleep(0.05)
    else:
        pytest.fail("Live Streamable HTTP server failed to become healthy")

    try:
        # Health check does not leak Server header
        health = httpx.get(f"{base_url}/healthz", timeout=2.0)
        assert health.status_code == 200
        assert "server" not in health.headers

        # Unauthenticated MCP call rejected with 401
        unauth = httpx.post(
            f"{base_url}/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            timeout=2.0,
        )
        assert unauth.status_code == 401

        # Authenticated via GitHub OIDC RS256 JWT using real MCP Streamable HTTP client
        oidc_jwt = keypair.create_token(
            subject="repo:lokranjanp/garminmcp:ref:refs/heads/main",
            issuer=security.GITHUB_OIDC_ISSUER,
            audience=OIDC_AUDIENCE,
            expires_in_seconds=300,
            additional_claims={
                "repository": ALLOWED_REPO,
                "ref": "refs/heads/main",
            },
        )

        async def verify_mcp_client(token: str):
            transport = StreamableHttpTransport(
                url=f"{base_url}/mcp",
                headers={"Authorization": f"Bearer {token}"},
            )
            async with Client(transport) as mcp_client:
                tools = await mcp_client.list_tools()
                names = {t.name for t in tools}
                assert len(names) == 11
                assert "garmin_connect_api" not in names
                assert "garmin_login" not in names
                assert "garmin_resume_session" not in names

                dt_res = await mcp_client.call_tool("garmin_current_datetime", {})
                dt_payload = json.loads(dt_res.content[0].text)
                assert "date_iso" in dt_payload

                act_res = await mcp_client.call_tool("garmin_activities", {"start": 0, "limit": 5})
                act_payload = json.loads(act_res.content[0].text)
                assert act_payload == [{"activityId": 777, "activityName": "Tempo Run"}]

        asyncio.run(verify_mcp_client(oidc_jwt))

        # Authenticated via Bearer token also works in MCP_AUTH_MODE=both
        asyncio.run(verify_mcp_client(VALID_BEARER))

        # Spoofed/unauthorized repo OIDC JWT fails MCP connection
        bad_repo_jwt = keypair.create_token(
            issuer=security.GITHUB_OIDC_ISSUER,
            audience=OIDC_AUDIENCE,
            expires_in_seconds=300,
            additional_claims={"repository": "attacker/fork", "ref": "refs/heads/main"},
        )
        with pytest.raises((McpError, httpx.HTTPStatusError, Exception)):
            asyncio.run(verify_mcp_client(bad_repo_jwt))
    finally:
        uv_server.should_exit = True
        thread.join(timeout=5)


def test_oidc_rejects_missing_exp_and_algorithm_confusion():
    from authlib.jose import JsonWebToken

    keypair = RSAKeyPair.generate()
    verifier = security.GitHubOIDCVerifier(
        audience=OIDC_AUDIENCE,
        allowed_repositories=[ALLOWED_REPO],
        public_key=keypair.public_key,
    )

    # 1. Validly RS256-signed JWT that omits the 'exp' claim must be rejected
    jwt_rs256 = JsonWebToken(["RS256"])
    no_exp_token = jwt_rs256.encode(
        {"alg": "RS256"},
        {
            "iss": security.GITHUB_OIDC_ISSUER,
            "aud": OIDC_AUDIENCE,
            "sub": "repo:lokranjanp/garminmcp:ref:refs/heads/main",
            "repository": ALLOWED_REPO,
        },
        keypair.private_key.get_secret_value(),
    ).decode("utf-8")
    assert asyncio.run(verifier.verify_token(no_exp_token)) is None

    # 2. HS256 algorithm-confusion JWT signed using the RSA public key as HMAC secret must fail
    import base64
    import hashlib
    import hmac

    def _b64url_bytes(raw: bytes) -> str:
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")

    def _b64url(data: dict) -> str:
        return _b64url_bytes(json.dumps(data, separators=(",", ":")).encode("utf-8"))

    hs_header = _b64url({"alg": "HS256", "typ": "JWT"})
    hs_payload = _b64url({
        "iss": security.GITHUB_OIDC_ISSUER,
        "aud": OIDC_AUDIENCE,
        "exp": int(time.time()) + 300,
        "repository": ALLOWED_REPO,
    })
    signing_input = f"{hs_header}.{hs_payload}".encode("ascii")
    hs_sig = _b64url_bytes(
        hmac.new(keypair.public_key.encode("utf-8"), signing_input, hashlib.sha256).digest()
    )
    confused_token = f"{hs_header}.{hs_payload}.{hs_sig}"
    assert asyncio.run(verifier.verify_token(confused_token)) is None

    # 3. Unsigned alg:none JWT must fail
    none_token = (
        f"{_b64url({'alg': 'none', 'typ': 'JWT'})}."
        f"{_b64url({'iss': security.GITHUB_OIDC_ISSUER, 'aud': OIDC_AUDIENCE, 'exp': int(time.time()) + 300, 'repository': ALLOWED_REPO})}."
    )
    assert asyncio.run(verifier.verify_token(none_token)) is None


def test_chunked_body_limit_and_cloudflare_ip_rate_limiting():
    manager, _ = _make_mocked_manager()
    app = server.create_http_app(
        env={
            "MCP_AUTH_MODE": "bearer",
            "MCP_BEARER_TOKEN": VALID_BEARER,
            "MCP_MAX_BODY_BYTES": "256",
            "MCP_RATE_LIMIT_REQUESTS": "2",
            "MCP_RATE_LIMIT_WINDOW_SECONDS": "60",
            "TRUST_CLOUDFLARE_HEADERS": "true",
        },
        session_manager=manager,
    )

    async def checks(http_client: httpx.AsyncClient):
        # Chunked streaming body with no Content-Length exceeding 256 bytes -> 413
        async def big_stream():
            yield b'{"jsonrpc":"2.0","id":1,"method":"ping","params":{"pad":"'
            yield b"a" * 300
            yield b'"}}'

        stream_resp = await http_client.post(
            "/mcp",
            headers={
                "Authorization": f"Bearer {VALID_BEARER}",
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                "CF-Connecting-IP": "198.51.100.1",
            },
            content=big_stream(),
        )
        assert stream_resp.status_code == 413

        # Same CF-Connecting-IP hits limit (2nd request allowed -> 401/400, 3rd -> 429)
        r2 = await http_client.post(
            "/mcp", headers={"CF-Connecting-IP": "198.51.100.1"}, json={"jsonrpc": "2.0"}
        )
        assert r2.status_code == 401
        r3 = await http_client.post(
            "/mcp", headers={"CF-Connecting-IP": "198.51.100.1"}, json={"jsonrpc": "2.0"}
        )
        assert r3.status_code == 429

        # Distinct CF-Connecting-IP gets its own rate-limit bucket when trusted
        other_ip = await http_client.post(
            "/mcp", headers={"CF-Connecting-IP": "203.0.113.9"}, json={"jsonrpc": "2.0"}
        )
        assert other_ip.status_code == 401

        # Null origin (sandboxed iframe / file://) rejected with 403
        null_origin = await http_client.post(
            "/mcp",
            headers={"Origin": "null", "CF-Connecting-IP": "203.0.113.10"},
            json={"jsonrpc": "2.0"},
        )
        assert null_origin.status_code == 403

    _run_asgi(app, checks)


def test_garth_token_in_memory_and_concurrent_tool_calls(monkeypatch, tmp_path):
    import base64
    from dataclasses import asdict

    from garth.auth_tokens import OAuth1Token, OAuth2Token

    oauth1 = OAuth1Token(oauth_token="tok1", oauth_token_secret="sec1", domain="garmin.com")
    oauth2 = OAuth2Token(
        scope="CONNECT_READ",
        jti="jti-1",
        token_type="Bearer",
        access_token="access-1",
        refresh_token="refresh-1",
        expires_in=3600,
        expires_at=int(time.time()) + 3600,
        refresh_token_expires_in=86400,
        refresh_token_expires_at=int(time.time()) + 86400,
    )
    bundle = base64.b64encode(json.dumps([asdict(oauth1), asdict(oauth2)]).encode()).decode()

    monkeypatch.setenv("GARTH_TOKEN", bundle)
    monkeypatch.delenv("GARTH_HOME", raising=False)
    monkeypatch.setenv("GARTH_SESSION_PATH", str(tmp_path / "should_not_exist"))

    manager = server.GarminSessionManager(remote=True)
    client = manager.ensure_client()
    assert client.oauth1_token.oauth_token == "tok1"
    assert client.oauth2_token.access_token == "access-1"
    assert not (tmp_path / "should_not_exist").exists()

    # Verify concurrent async tool calls serialize safely without race errors
    mock_client = Mock()
    mock_client.oauth1_token = oauth1
    mock_client.connectapi.return_value = [{"activityId": 1, "activityName": "Run"}]
    manager._client = mock_client
    mcp_srv = server.create_server(remote=True, session_manager=manager)

    async def run_parallel():
        async with Client(mcp_srv) as c:
            results = await asyncio.gather(
                *[c.call_tool("garmin_activities", {"start": 0, "limit": 5}) for _ in range(5)]
            )
            return [json.loads(r.content[0].text) for r in results]

    outputs = asyncio.run(run_parallel())
    assert len(outputs) == 5
    assert all(out == [{"activityId": 1, "activityName": "Run"}] for out in outputs)


def test_cli_streamable_http_subprocess_fail_closed_and_smoke():
    import os
    import subprocess
    import sys

    # 1. Fail-closed: starting streamable-http without MCP_AUTH_MODE must exit non-zero
    fail_env = {
        "PATH": os.environ.get("PATH", ""),
        "MCP_TRANSPORT": "streamable-http",
        "HOST": "127.0.0.1",
        "PORT": str(_free_port()),
    }
    proc_fail = subprocess.run(
        [sys.executable, "-m", "garmin_mcp"],
        env=fail_env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert proc_fail.returncode != 0
    assert "MCP_AUTH_MODE" in proc_fail.stderr

    # 2. Live subprocess smoke test with Bearer auth
    port = _free_port()
    ok_env = {
        "PATH": os.environ.get("PATH", ""),
        "MCP_TRANSPORT": "streamable-http",
        "HOST": "127.0.0.1",
        "PORT": str(port),
        "MCP_AUTH_MODE": "bearer",
        "MCP_BEARER_TOKEN": VALID_BEARER,
    }
    proc = subprocess.Popen(
        [sys.executable, "-m", "garmin_mcp"],
        env=ok_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    base_url = f"http://127.0.0.1:{port}"
    try:
        deadline = time.time() + 10
        while time.time() < deadline:
            try:
                r = httpx.get(f"{base_url}/healthz", timeout=1.0)
                if r.status_code == 200:
                    break
            except Exception:
                time.sleep(0.1)
        else:
            pytest.fail("Subprocess streamable-http server failed to start")

        assert httpx.post(f"{base_url}/mcp", json={"jsonrpc": "2.0"}).status_code == 401

        async def smoke():
            transport = StreamableHttpTransport(
                url=f"{base_url}/mcp",
                headers={"Authorization": f"Bearer {VALID_BEARER}"},
            )
            async with Client(transport) as c:
                tools = await c.list_tools()
                assert len(tools) == 11
                res = await c.call_tool("garmin_current_datetime", {})
                assert "date_iso" in json.loads(res.content[0].text)

        asyncio.run(smoke())
    finally:
        proc.terminate()
        proc.wait(timeout=5)

