# Garmin MCP

Hardened, read-only MCP server exposing Garmin Connect health and activity metrics via [garth](https://github.com/matin/garth) and [fastMCP](https://github.com/jlowin/fastmcp).

Supports:
- **Local / GitHub Actions `stdio` transport** (default, for Claude Desktop, Cursor, or LangGraph agents running in a GitHub Actions job)
- **Remote stateless Streamable HTTP transport** (`MCP_TRANSPORT=streamable-http`), hardened with fail-closed auth and HTTP security middleware.

## Security Model

- **Strictly read-only toolset (11 tools):** Arbitrary API passthrough (`garmin_connect_api`) and agent-callable credential/filesystem tools (`garmin_login`, `garmin_resume_session`) are removed.
- **Fail-closed remote authentication:** Remote HTTP mode refuses to start unless `MCP_AUTH_MODE` is configured (`github_oidc`, `bearer`, or `both`).
  - `github_oidc` verifies RS256 JWTs against GitHub's JWKS (`https://token.actions.githubusercontent.com/.well-known/jwks`), pinning `iss`, `aud`, `exp`, `nbf`, and `repository` (plus optional `ref`, `environment`, `job_workflow_ref`, `repository_owner`).
  - `bearer` uses constant-time (`hmac.compare_digest`) comparison and enforces a 32-character minimum secret length.
- **In-memory Garmin auth with MFA:** Uses `GARTH_TOKEN` (base64 token bundle from `garth.client.dumps()`) loaded purely in memory—no Garmin password stored remotely and no plaintext token files written to disk. Password login is disabled by default in remote mode.
- **Input & transport hardening:** Strict ISO `YYYY-MM-DD` date regexes, positive integer `activity_id`, URL-encoded display names, bounded pagination/date ranges, PII/GPS redaction by default (`GARMIN_REDACT_PII=true`), sanitized errors, security headers, Host/Origin checks, 64 KiB body limit, and sliding-window rate limiting.

## Generating `GARTH_TOKEN` (One-Time Local Setup)

Enable MFA on your Garmin account, then generate a base64 token bundle locally:

```bash
# Convert an existing ~/.garth session:
uv run python scripts/export_garth_token.py --from-session ~/.garth

# Or log in interactively (prompts for password and MFA code):
uv run python scripts/export_garth_token.py --login
```

Store the resulting token in your GitHub Actions Secrets (or container secret store) as `GARTH_TOKEN`.

## Remote Deployment (Docker / Streamable HTTP)

The repository includes a hardened non-root [Dockerfile](Dockerfile) exposing `/mcp` and `/healthz`:

```bash
docker build -t garmin-mcp .
```

### Required Remote Environment Variables

| Variable | Description |
| --- | --- |
| `MCP_TRANSPORT` | `streamable-http` (set in `Dockerfile`) |
| `GARTH_TOKEN` | Base64 `garth` token bundle (stored as a secret) |
| `MCP_AUTH_MODE` | `github_oidc`, `bearer`, or `both` |
| `MCP_OIDC_AUDIENCE` | Required for `github_oidc` (e.g., `https://your-mcp-host.example`) |
| `GITHUB_ALLOWED_REPOS` | Required for `github_oidc` (comma-separated `owner/repo`) |
| `MCP_BEARER_TOKEN` | Required for `bearer`/`both` (high-entropy secret, >= 32 chars) |

### Optional Hardening Variables

| Variable | Default | Description |
| --- | --- | --- |
| `GITHUB_ALLOWED_REFS` | *(unset)* | Comma-separated allowed refs (e.g., `refs/heads/main`) |
| `GITHUB_ALLOWED_ENVIRONMENTS` | *(unset)* | Comma-separated allowed GitHub Actions environments |
| `GITHUB_ALLOWED_WORKFLOW_REFS` | *(unset)* | Comma-separated allowed `job_workflow_ref` values |
| `MCP_ALLOWED_HOSTS` | *(unset)* | Comma-separated allowed `Host` header values |
| `MCP_ALLOWED_ORIGINS` | *(unset)* | Comma-separated allowed `Origin` headers (default blocks all browser origins) |
| `MCP_MAX_BODY_BYTES` | `65536` | Maximum HTTP request payload size |
| `MCP_RATE_LIMIT_REQUESTS` | `60` | Max requests per window per client |
| `MCP_RATE_LIMIT_WINDOW_SECONDS` | `60` | Sliding rate-limit window in seconds |
| `TRUST_PROXY_HEADERS` | `false` (`true` in `Dockerfile`) | Use rightmost `X-Forwarded-For` IP appended by a trusted reverse proxy |
| `TRUST_CLOUDFLARE_HEADERS` | `false` | Use `CF-Connecting-IP` for rate limiting behind Cloudflare |
| `GARMIN_REDACT_PII` | `true` | Strip GPS coordinates, home location, email, device serials, and tokens |
| `MCP_HTTP_PATH` | `/mcp` | Streamable HTTP endpoint path (`GET /healthz` is unauthenticated) |

## Local MCP Config (`stdio`)

Use the **full path** to `uv` (e.g., `which uv`). Pin to a specific commit SHA when running from GitHub:

```json
{
  "mcpServers": {
    "garmin": {
      "command": "/Users/YOUR_USER/.local/bin/uv",
      "args": ["tool", "run", "--from", "git+https://github.com/lokranjanp/garminmcp@<COMMIT_SHA>", "garmin-mcp"],
      "env": {
        "GARTH_TOKEN": "<base64-token-from-export_garth_token.py>"
      }
    }
  }
}
```

Or use a saved local session directory:

```json
{
  "GARTH_SESSION_PATH": "/Users/YOUR_USER/.garth"
}
```

See [reconfiguration guidance](scripts/clear-and-reconfigure.md) after updating an existing local installation.

## Tools (11, Read-Only)

1. `garmin_current_datetime` — Current local and UTC date/time, ISO date, and weekday.
2. `garmin_user_profile` — Profile, display name, and timezone (PII redacted by default).
3. `garmin_user_settings` — Units and preferences.
4. `garmin_metric` — Daily or weekly series (`steps`, `sleep`, `stress`, `hydration`, `intensity_minutes`, `hrv`; `count` 1..90).
5. `garmin_data` — Detailed `sleep`, `hrv`, `weight`, `body_battery_events`, or `body_battery_stress` (`days` 1..30).
6. `garmin_activities` — List activities (`start` 0..10000, `limit` 1..100; GPS/location redacted by default).
7. `garmin_activity_details` — Full details for a numeric `activity_id`.
8. `garmin_activity_types` — Activity type IDs and keys.
9. `garmin_daily_summary` — One-day wellness biomarkers for `YYYY-MM-DD`.
10. `garmin_resting_heart_rate` — Resting heart rate over 1..90 days.
11. `garmin_summary_report` — Aggregated biomarker and activity summary (`daily`, `weekly`, `biweekly`, `monthly`; 120s TTL cache).

## Development Checks

```bash
uv sync --locked --extra dev
uv run pytest
uv run ruff check .
```
