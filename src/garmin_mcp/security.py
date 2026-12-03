"""Authentication and HTTP transport security controls for remote MCP hosting."""

from __future__ import annotations

import hmac
import logging
import os
import threading
import time
from collections import deque
from collections.abc import Mapping, Sequence
from typing import Any

from fastmcp.server.auth.providers.jwt import AccessToken, JWTVerifier, TokenVerifier
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

logger = logging.getLogger(__name__)

MIN_BEARER_TOKEN_LENGTH = 32
GITHUB_OIDC_ISSUER = "https://token.actions.githubusercontent.com"
GITHUB_OIDC_JWKS_URI = "https://token.actions.githubusercontent.com/.well-known/jwks"

DEFAULT_MAX_BODY_BYTES = 64 * 1024  # 64 KiB
DEFAULT_RATE_LIMIT_REQUESTS = 60
DEFAULT_RATE_LIMIT_WINDOW_SECONDS = 60

SECURITY_HEADERS: tuple[tuple[bytes, bytes], ...] = (
    (b"x-content-type-options", b"nosniff"),
    (b"x-frame-options", b"DENY"),
    (b"cache-control", b"no-store"),
    (b"referrer-policy", b"no-referrer"),
    (b"content-security-policy", b"default-src 'none'"),
)


def _split_csv(value: str | None) -> list[str]:
    if not value:
        return []
    return [part.strip() for part in value.split(",") if part.strip()]


def _parse_bool(value: str | None, default: bool = False) -> bool:
    if value is None or value == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _parse_positive_int(value: str | None, default: int, *, name: str) -> int:
    if value is None or value == "":
        return default
    try:
        parsed = int(value)
    except ValueError as exc:
        raise ValueError(f"{name} must be a positive integer") from exc
    if parsed <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return parsed


class BearerTokenVerifier(TokenVerifier):
    """Constant-time bearer token verifier enforcing minimum token entropy/length."""

    def __init__(
        self,
        tokens: Sequence[str],
        *,
        client_id: str = "bearer-client",
        scopes: list[str] | None = None,
        min_length: int = MIN_BEARER_TOKEN_LENGTH,
    ) -> None:
        cleaned = [t.strip() for t in tokens if t and t.strip()]
        if not cleaned:
            raise ValueError("At least one bearer token must be configured")
        for tok in cleaned:
            if len(tok) < min_length:
                raise ValueError(
                    f"Bearer token is too short ({len(tok)} chars); minimum is {min_length} chars"
                )
        super().__init__(required_scopes=scopes)
        self._tokens = tuple(cleaned)
        self._client_id = client_id
        self._scopes = list(scopes or [])

    async def verify_token(self, token: str) -> AccessToken | None:
        if not token:
            return None
        matched = False
        for expected in self._tokens:
            if hmac.compare_digest(token.encode("utf-8"), expected.encode("utf-8")):
                matched = True
        if not matched:
            return None
        return AccessToken(
            token=token,
            client_id=self._client_id,
            scopes=self._scopes,
            expires_at=None,
            claims={"auth_method": "bearer"},
        )


class GitHubOIDCVerifier(JWTVerifier):
    """Verify GitHub Actions OIDC JWTs with strict repository, ref, and expiry checks."""

    def __init__(
        self,
        *,
        audience: str | list[str],
        allowed_repositories: Sequence[str],
        issuer: str = GITHUB_OIDC_ISSUER,
        jwks_uri: str | None = GITHUB_OIDC_JWKS_URI,
        public_key: str | None = None,
        allowed_refs: Sequence[str] | None = None,
        allowed_environments: Sequence[str] | None = None,
        allowed_workflow_refs: Sequence[str] | None = None,
        allowed_owners: Sequence[str] | None = None,
        clock_skew_seconds: int = 30,
        algorithm: str = "RS256",
    ) -> None:
        if not audience or (isinstance(audience, str) and not audience.strip()):
            raise ValueError("GitHub OIDC audience must be configured")
        repos = {r.strip().lower() for r in allowed_repositories if r and r.strip()}
        if not repos:
            raise ValueError("At least one allowed GitHub repository must be configured")

        jwt_kwargs: dict[str, Any] = {
            "issuer": issuer,
            "audience": audience,
            "algorithm": algorithm,
        }
        if public_key:
            jwt_kwargs["public_key"] = public_key
        else:
            jwt_kwargs["jwks_uri"] = jwks_uri or GITHUB_OIDC_JWKS_URI

        super().__init__(**jwt_kwargs)
        self._allowed_repositories = frozenset(repos)
        self._allowed_refs = frozenset(r.strip() for r in (allowed_refs or []) if r and r.strip())
        self._allowed_environments = frozenset(
            e.strip() for e in (allowed_environments or []) if e and e.strip()
        )
        self._allowed_workflow_refs = frozenset(
            w.strip().lower() for w in (allowed_workflow_refs or []) if w and w.strip()
        )
        self._allowed_owners = frozenset(
            o.strip().lower() for o in (allowed_owners or []) if o and o.strip()
        )
        self._clock_skew_seconds = max(0, clock_skew_seconds)

    async def load_access_token(self, token: str) -> AccessToken | None:
        access = await super().load_access_token(token)
        if access is None:
            return None

        claims = access.claims or {}
        now = time.time()

        # Require an explicit, valid numeric expiration claim (exp).
        exp = claims.get("exp")
        if isinstance(exp, bool) or not isinstance(exp, (int, float)):
            logger.warning("OIDC token rejected: missing or invalid exp claim")
            return None
        if exp <= now:
            logger.warning("OIDC token rejected: token expired")
            return None

        # Enforce not-before (nbf) if present.
        nbf = claims.get("nbf")
        if nbf is not None:
            if isinstance(nbf, bool) or not isinstance(nbf, (int, float)):
                logger.warning("OIDC token rejected: invalid nbf claim")
                return None
            if nbf > now + self._clock_skew_seconds:
                logger.warning("OIDC token rejected: token not yet valid (nbf)")
                return None

        # Validate GitHub repository claim.
        repo = claims.get("repository")
        if not isinstance(repo, str) or repo.strip().lower() not in self._allowed_repositories:
            logger.warning("OIDC token rejected: repository claim not allowed")
            return None

        if self._allowed_owners:
            owner = claims.get("repository_owner")
            if not isinstance(owner, str) or owner.strip().lower() not in self._allowed_owners:
                logger.warning("OIDC token rejected: repository_owner claim not allowed")
                return None

        if self._allowed_refs:
            ref = claims.get("ref")
            if not isinstance(ref, str) or ref not in self._allowed_refs:
                logger.warning("OIDC token rejected: ref claim not allowed")
                return None

        if self._allowed_environments:
            env_claim = claims.get("environment")
            if not isinstance(env_claim, str) or env_claim not in self._allowed_environments:
                logger.warning("OIDC token rejected: environment claim not allowed")
                return None

        if self._allowed_workflow_refs:
            wf_ref = claims.get("job_workflow_ref")
            if not isinstance(wf_ref, str) or wf_ref.strip().lower() not in self._allowed_workflow_refs:
                logger.warning("OIDC token rejected: job_workflow_ref claim not allowed")
                return None

        return access


class CompositeTokenVerifier(TokenVerifier):
    """Accept a bearer token if any configured underlying verifier accepts it."""

    def __init__(self, verifiers: Sequence[TokenVerifier]) -> None:
        if not verifiers:
            raise ValueError("CompositeTokenVerifier requires at least one verifier")
        super().__init__()
        self._verifiers = tuple(verifiers)

    async def verify_token(self, token: str) -> AccessToken | None:
        for verifier in self._verifiers:
            result = await verifier.verify_token(token)
            if result is not None:
                return result
        return None


def build_auth_provider_from_env(env: Mapping[str, str] | None = None) -> TokenVerifier:
    """
    Build a fail-closed TokenVerifier from environment variables for remote HTTP hosting.

    Supported MCP_AUTH_MODE values:
      - "github_oidc": Verify GitHub Actions OIDC JWTs (requires MCP_OIDC_AUDIENCE and
        GITHUB_ALLOWED_REPOS; optionally GITHUB_ALLOWED_REFS, GITHUB_ALLOWED_ENVIRONMENTS,
        GITHUB_ALLOWED_WORKFLOW_REFS, GITHUB_ALLOWED_OWNERS).
      - "bearer": Constant-time high-entropy bearer token(s) via MCP_BEARER_TOKEN
        (and optional MCP_BEARER_TOKEN_SECONDARY for rotation). Minimum 32 chars.
      - "both": Accept either a valid GitHub OIDC JWT or a valid bearer token.
    """
    source = os.environ if env is None else env
    mode = (source.get("MCP_AUTH_MODE") or "").strip().lower()
    if mode not in {"github_oidc", "bearer", "both"}:
        raise ValueError(
            "Remote HTTP mode requires MCP_AUTH_MODE to be set to 'github_oidc', 'bearer', or 'both'"
        )

    verifiers: list[TokenVerifier] = []

    if mode in {"github_oidc", "both"}:
        audience_list = _split_csv(source.get("MCP_OIDC_AUDIENCE"))
        if not audience_list:
            raise ValueError("MCP_OIDC_AUDIENCE is required when MCP_AUTH_MODE uses github_oidc")
        audience: str | list[str] = audience_list[0] if len(audience_list) == 1 else audience_list

        allowed_repos = _split_csv(source.get("GITHUB_ALLOWED_REPOS"))
        if not allowed_repos:
            raise ValueError("GITHUB_ALLOWED_REPOS is required when MCP_AUTH_MODE uses github_oidc")

        verifiers.append(
            GitHubOIDCVerifier(
                audience=audience,
                allowed_repositories=allowed_repos,
                issuer=(source.get("MCP_OIDC_ISSUER") or GITHUB_OIDC_ISSUER).strip(),
                jwks_uri=(source.get("MCP_OIDC_JWKS_URI") or GITHUB_OIDC_JWKS_URI).strip(),
                public_key=(source.get("MCP_OIDC_PUBLIC_KEY") or "").strip() or None,
                allowed_refs=_split_csv(source.get("GITHUB_ALLOWED_REFS")),
                allowed_environments=_split_csv(source.get("GITHUB_ALLOWED_ENVIRONMENTS")),
                allowed_workflow_refs=_split_csv(source.get("GITHUB_ALLOWED_WORKFLOW_REFS")),
                allowed_owners=_split_csv(source.get("GITHUB_ALLOWED_OWNERS")),
            )
        )

    if mode in {"bearer", "both"}:
        tokens = []
        primary = (source.get("MCP_BEARER_TOKEN") or "").strip()
        if primary:
            tokens.append(primary)
        secondary = (source.get("MCP_BEARER_TOKEN_SECONDARY") or "").strip()
        if secondary:
            tokens.append(secondary)
        verifiers.append(BearerTokenVerifier(tokens))

    if len(verifiers) == 1:
        return verifiers[0]
    return CompositeTokenVerifier(verifiers)


def _get_header(scope: Scope, name: bytes) -> str | None:
    target = name.lower()
    for header_name, header_value in scope.get("headers") or ():
        if header_name.lower() == target:
            return header_value.decode("latin-1").strip()
    return None


class SecurityHeadersMiddleware:
    """Attach hardened HTTP security headers to every HTTP response."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers") or ())
                existing = {k.lower() for k, _ in headers}
                for key, value in SECURITY_HEADERS:
                    if key not in existing:
                        headers.append((key, value))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_headers)


class OriginHostValidationMiddleware:
    """Protect against DNS rebinding and unauthorized cross-origin browser requests."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        allowed_hosts: Sequence[str] = (),
        allowed_origins: Sequence[str] = (),
    ) -> None:
        self.app = app
        self._allowed_hosts = frozenset(h.strip().lower() for h in allowed_hosts if h and h.strip())
        self._allowed_origins = frozenset(
            o.strip().rstrip("/").lower() for o in allowed_origins if o and o.strip()
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        if self._allowed_hosts:
            host = _get_header(scope, b"host")
            host_lower = (host or "").lower()
            host_no_port = host_lower.split(":", 1)[0] if ":" in host_lower else host_lower
            if host_lower not in self._allowed_hosts and host_no_port not in self._allowed_hosts:
                resp = JSONResponse({"error": "Host not allowed"}, status_code=403)
                await resp(scope, receive, send)
                return

        origin = _get_header(scope, b"origin")
        if origin is not None:
            normalized_origin = origin.rstrip("/").lower()
            if normalized_origin not in self._allowed_origins:
                resp = JSONResponse({"error": "Origin not allowed"}, status_code=403)
                await resp(scope, receive, send)
                return

        await self.app(scope, receive, send)


class MaxBodySizeMiddleware:
    """Reject HTTP requests whose payload exceeds a strict byte limit."""

    def __init__(self, app: ASGIApp, *, max_bytes: int = DEFAULT_MAX_BODY_BYTES) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        content_length = _get_header(scope, b"content-length")
        if content_length is not None:
            try:
                declared = int(content_length)
            except ValueError:
                resp = JSONResponse({"error": "Invalid Content-Length"}, status_code=400)
                await resp(scope, receive, send)
                return
            if declared < 0 or declared > self.max_bytes:
                resp = JSONResponse({"error": "Payload too large"}, status_code=413)
                await resp(scope, receive, send)
                return

        method = (scope.get("method") or "GET").upper()
        if method not in {"POST", "PUT", "PATCH"}:
            await self.app(scope, receive, send)
            return

        # Read up to max_bytes + 1 before invoking downstream auth/MCP handlers so
        # chunked transfers without Content-Length are always rejected with 413.
        chunks: list[bytes] = []
        total = 0
        more_body = True
        while more_body:
            message = await receive()
            msg_type = message["type"]
            if msg_type == "http.disconnect":
                return
            if msg_type != "http.request":
                continue
            chunk = message.get("body", b"")
            total += len(chunk)
            if total > self.max_bytes:
                resp = JSONResponse({"error": "Payload too large"}, status_code=413)
                await resp(scope, receive, send)
                return
            if chunk:
                chunks.append(chunk)
            more_body = bool(message.get("more_body", False))

        buffered_body = b"".join(chunks)
        body_sent = False

        async def replay_receive() -> Message:
            nonlocal body_sent
            if not body_sent:
                body_sent = True
                return {"type": "http.request", "body": buffered_body, "more_body": False}
            return await receive()

        await self.app(scope, replay_receive, send)


class RateLimitMiddleware:
    """In-memory sliding-window per-client rate limiter with optional proxy header trust."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        max_requests: int = DEFAULT_RATE_LIMIT_REQUESTS,
        window_seconds: int = DEFAULT_RATE_LIMIT_WINDOW_SECONDS,
        trust_cloudflare_headers: bool = False,
        trust_proxy_headers: bool = False,
        exempt_paths: Sequence[str] = ("/healthz",),
    ) -> None:
        self.app = app
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self.trust_cloudflare_headers = trust_cloudflare_headers
        self.trust_proxy_headers = trust_proxy_headers
        self.exempt_paths = frozenset(exempt_paths)
        self._buckets: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def _client_key(self, scope: Scope) -> str:
        if self.trust_cloudflare_headers:
            cf_ip = _get_header(scope, b"cf-connecting-ip")
            if cf_ip:
                return f"cf:{cf_ip}"
        if self.trust_proxy_headers:
            xff = _get_header(scope, b"x-forwarded-for")
            if xff:
                # Use the rightmost entry appended by the trusted reverse proxy
                # rather than client-spoofable leftmost entries.
                parts = [p.strip() for p in xff.split(",") if p.strip()]
                if parts:
                    return f"xff:{parts[-1]}"
        client = scope.get("client")
        if client and client[0]:
            return f"ip:{client[0]}"
        return "ip:unknown"

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        if scope.get("path") in self.exempt_paths:
            await self.app(scope, receive, send)
            return

        now = time.monotonic()
        cutoff = now - self.window_seconds
        key = self._client_key(scope)

        retry_after = 0
        allowed = True
        with self._lock:
            # Periodic cleanup to bound memory if many distinct IPs connect
            if len(self._buckets) > 4096:
                stale = [k for k, q in self._buckets.items() if not q or q[-1] < cutoff]
                for k in stale:
                    del self._buckets[k]

            bucket = self._buckets.setdefault(key, deque())
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()

            if len(bucket) >= self.max_requests:
                allowed = False
                retry_after = max(1, int(bucket[0] + self.window_seconds - now) + 1)
            else:
                bucket.append(now)

        if not allowed:
            resp = JSONResponse(
                {"error": "Too many requests"},
                status_code=429,
                headers={"Retry-After": str(retry_after)},
            )
            await resp(scope, receive, send)
            return

        await self.app(scope, receive, send)


def apply_http_security_middleware(
    app: Any,
    *,
    env: Mapping[str, str] | None = None,
) -> Any:
    """
    Attach security middlewares to a Starlette app so they execute outermost
    (before FastMCP auth/routing).
    """
    source = os.environ if env is None else env
    allowed_hosts = _split_csv(source.get("MCP_ALLOWED_HOSTS"))
    allowed_origins = _split_csv(source.get("MCP_ALLOWED_ORIGINS"))
    max_body_bytes = _parse_positive_int(
        source.get("MCP_MAX_BODY_BYTES"),
        DEFAULT_MAX_BODY_BYTES,
        name="MCP_MAX_BODY_BYTES",
    )
    max_requests = _parse_positive_int(
        source.get("MCP_RATE_LIMIT_REQUESTS"),
        DEFAULT_RATE_LIMIT_REQUESTS,
        name="MCP_RATE_LIMIT_REQUESTS",
    )
    window_seconds = _parse_positive_int(
        source.get("MCP_RATE_LIMIT_WINDOW_SECONDS"),
        DEFAULT_RATE_LIMIT_WINDOW_SECONDS,
        name="MCP_RATE_LIMIT_WINDOW_SECONDS",
    )
    trust_cf = _parse_bool(source.get("TRUST_CLOUDFLARE_HEADERS"), default=False)
    trust_proxy = _parse_bool(source.get("TRUST_PROXY_HEADERS"), default=False)

    # Starlette's add_middleware inserts at index 0 (outermost).
    # Order added (inner -> outer): MaxBody -> RateLimit -> OriginHost -> SecurityHeaders
    # Execution order on request: SecurityHeaders -> OriginHost -> RateLimit -> MaxBody -> Auth -> MCP
    app.add_middleware(MaxBodySizeMiddleware, max_bytes=max_body_bytes)
    app.add_middleware(
        RateLimitMiddleware,
        max_requests=max_requests,
        window_seconds=window_seconds,
        trust_cloudflare_headers=trust_cf,
        trust_proxy_headers=trust_proxy,
    )
    app.add_middleware(
        OriginHostValidationMiddleware,
        allowed_hosts=allowed_hosts,
        allowed_origins=allowed_origins,
    )
    app.add_middleware(SecurityHeadersMiddleware)
    return app
