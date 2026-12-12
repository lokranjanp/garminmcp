<!-- mcp-name: io.github.lokranjanp/garminmcp -->

# Garmin MCP

[![CI & MCP Smoke Tests](https://github.com/lokranjanp/garminmcp/actions/workflows/ci.yml/badge.svg)](https://github.com/lokranjanp/garminmcp/actions/workflows/ci.yml)
[![License: Apache-2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](pyproject.toml)
[![Garmin Connect Personal API](https://img.shields.io/badge/Garmin-Official_Personal_API-007CC3.svg)](https://developer.garmin.com/gc-developer-program/personal/personal-api/)
[![MCP Registry](https://img.shields.io/badge/MCP_Registry-io.github.lokranjanp%2Fgarminmcp-6B4FBB.svg)](server.json)

Hardened, strictly read-only [Model Context Protocol (MCP)](https://modelcontextprotocol.io/) server for the **official [Garmin Connect Personal API](https://developer.garmin.com/gc-developer-program/personal/personal-api/)**.

Built directly on `fastmcp` and `httpx` — **no `garth`, no Garmin password/MFA scraping, no unofficial SSO cookies, and no OAuth session files on disk**.

Supports two transports out of the box:
- **Local / CI `stdio` transport** (default) — for [Alfred](https://github.com/lokranjanp/alfred), Claude Desktop, Cursor, VS Code, or GitHub Actions agents.
- **Remote stateless Streamable HTTP transport** (`MCP_TRANSPORT=streamable-http`) — hardened with fail-closed GitHub OIDC / Bearer authentication and ASGI security middleware for Cloudflare or cloud container deployments.

---

## Best Coupled with [Alfred](https://github.com/lokranjanp/alfred) — The Garmin Inference Engine

`garminmcp` is intentionally designed as a **thin, hardened, read-only telemetry layer** (just `fastmcp` + `httpx`, 11 focused tools, PII redaction by default). For automated health intelligence, trend modeling, charting, and daily briefings, pair it with **[Alfred](https://github.com/lokranjanp/alfred)** — the companion **LangGraph + Gemini + Garmin MCP** inference engine:

```text
Garmin Connect Personal API
        │  (ApiKey → in-memory Bearer token, auto-refresh on 401)
        ▼
  garminmcp (this repo)          ← Hardened read-only telemetry layer (11 tools, PII redacted)
        │  (stdio MCP)
        ▼
  Alfred (lokranjanp/alfred)     ← Garmin inference engine (LangGraph + Gemini)
        ├─ Deterministic 7-day baselines, trends & sleep assessment
        ├─ 0-LLM-token matplotlib PNG charts + visual HTML/CSS bars
        ├─ Smart LLM gating: Gemini runs only on rich activity or poor/fair sleep days
        │  (otherwise crisp deterministic template with 0 LLM calls)
        └─ Automated daily morning check-in email (GitHub Actions + iPhone automation)
```

### Why Separate Telemetry (`garminmcp`) from Inference (`alfred`)?

Earlier versions of this server bundled `garth` SSO auth, `matplotlib` plotting, statistical helpers, LIDA LLM charting, and SMTP email delivery inside one 20-tool MCP server. Splitting the stack delivers major wins for both interactive clients and autonomous agents:

- **Low context overhead:** AI clients (Claude Desktop, Cursor, Alfred) load **11 compact, read-only tools** instead of 20+ mixed-purpose tools.
- **Minimal attack & dependency surface:** Only `fastmcp` and `httpx` are installed — no `numpy`, `matplotlib`, SMTP credentials, or arbitrary API passthrough inside the MCP boundary.
- **Cost-efficient inference:** [Alfred](https://github.com/lokranjanp/alfred) handles deterministic baselines, 0-token charts, preference profiles (`config/preferences.yaml`), and selective Gemini calls (Sleep Recovery Playbooks & workout analysis) cleanly downstream of the MCP server.
- **Reusable anywhere:** The exact same `garminmcp` server powers both scheduled headless agents like Alfred and ad-hoc interactive Q&A in Claude Desktop or Cursor.

---

## Authentication: Official Garmin Connect Personal API (No `garth`)

`garminmcp` authenticates exclusively with Garmin's official Personal API (`https://personal.connectapi.garmin.com`).

1. Open [Garmin Connect Web → Personal API Token](https://connect.garmin.com/app/settings/personalApiToken) and generate a **Personal API key**.
2. Provide the key to `garminmcp` via either:
   - **Environment variable** *(recommended for CI, GitHub Actions, Docker, and remote servers)*:
     ```bash
     export GARMIN_PERSONAL_API_KEY="your-personal-api-key"
     ```
   - **Owner-readable local key file** *(recommended for Claude Desktop / Cursor / local CLI)*:
     ```bash
     mkdir -p ~/.config/garmin
     umask 077
     printf '%s\n' 'your-personal-api-key' > ~/.config/garmin/connect-personal-api-key
     chmod 600 ~/.config/garmin/connect-personal-api-key
     ```
     (You can also point `GARMIN_PERSONAL_API_KEY_FILE` to a custom file path. In remote HTTP mode, the default `~/.config/garmin/...` fallback is disabled unless `GARMIN_PERSONAL_API_KEY_FILE` is explicitly set.)

**How token lifecycle works:**
- The server exchanges `ApiKey <key>` directly with Garmin for a short-lived JWT bearer token (valid up to 24 hours).
- Bearer tokens stay **strictly in memory** and are automatically renewed if Garmin responds with HTTP `401`.
- Personal API keys can remain valid for up to 1 year; rotate the secret in your secret store when it expires. See the [Garmin Personal API FAQ](https://developer.garmin.com/gc-developer-program/personal/personal-faq/).

### Migrating from Legacy `garth` Versions

If you previously ran an older `garth`-based build:
- `GARMIN_EMAIL`, `GARMIN_PASSWORD`, and `~/.garth` session directories are **no longer used**.
- Legacy auth, raw passthrough, plotting, stats, LIDA, and SMTP tools (`garmin_login`, `garmin_resume_session`, `garmin_connect_api`, `garmin_stats`, `garmin_viz`, `garmin_lida_*`, `garmin_email_summary`) have been **removed**. Use [Alfred](https://github.com/lokranjanp/alfred) for deterministic charts, trend modeling, LLM coaching, and email briefings.
- See [scripts/clear-and-reconfigure.md](scripts/clear-and-reconfigure.md) for refreshing existing Claude Desktop / Cursor configs.

---

## Quick Start (`stdio` MCP Clients)

### Option 1: PyPI via `uvx` *(recommended)*

```json
{
  "mcpServers": {
    "garmin": {
      "command": "/Users/YOUR_USER/.local/bin/uvx",
      "args": ["garminmcplocal"],
      "env": {
        "GARMIN_PERSONAL_API_KEY_FILE": "/Users/YOUR_USER/.config/garmin/connect-personal-api-key"
      }
    }
  }
}
```

> Use the **full path** to `uvx` or `uv` (check with `which uvx` / `which uv`) for GUI clients like Claude Desktop on macOS. The PyPI distribution is published as `garminmcplocal` and provides the `garminmcplocal`, `garminmcp`, and `garmin-mcp` console scripts.

### Option 2: GitHub (Pinned Commit SHA)

```json
{
  "mcpServers": {
    "garmin": {
      "command": "/Users/YOUR_USER/.local/bin/uv",
      "args": [
        "tool", "run",
        "--from", "git+https://github.com/lokranjanp/garminmcp@<COMMIT_SHA>",
        "garmin-mcp"
      ],
      "env": {
        "GARMIN_PERSONAL_API_KEY_FILE": "/Users/YOUR_USER/.config/garmin/connect-personal-api-key"
      }
    }
  }
}
```

### Option 3: Docker / GHCR (`stdio`)

```json
{
  "mcpServers": {
    "garmin": {
      "command": "docker",
      "args": [
        "run", "-i", "--rm",
        "-e", "MCP_TRANSPORT=stdio",
        "-e", "GARMIN_PERSONAL_API_KEY",
        "ghcr.io/lokranjanp/garminmcp:0.2.1"
      ],
      "env": {
        "GARMIN_PERSONAL_API_KEY": "your-personal-api-key"
      }
    }
  }
}
```

---

## Tool Suite (11 Read-Only Tools)

Every tool is strictly read-only, enforces strict input validation (`YYYY-MM-DD` ISO dates, bounded integers/pagination), redacts PII/GPS by default (`GARMIN_REDACT_PII=true`), and declares MCP `ToolAnnotations` (`readOnlyHint=true`, `destructiveHint=false`, `idempotentHint=true`).

| # | Tool | Parameters & Bounds | Description |
|---|------|---------------------|-------------|
| | **Utility** | | |
| 1 | `garmin_current_datetime` | *(none)* | Current local and UTC date/time, ISO date, weekday, and timezone (no Garmin API call). |
| | **User** | | |
| 2 | `garmin_user_profile` | *(none)* | Profile settings, display name, and timezone (PII redacted by default). |
| 3 | `garmin_user_settings` | *(none)* | Garmin Connect units and user preferences. |
| | **Metric Series** | | |
| 4 | `garmin_metric` | `metric`, `period="daily"`, `end_date=None`, `count=7` (`1..90`) | Daily or weekly stat series. `metric`: `steps`, `sleep`, `stress`, `hydration`, `intensity_minutes`, `hrv`. `period="weekly"` is supported for `steps`, `stress`, and `intensity_minutes` (Monday-aligned calendar weeks). |
| | **Detailed Health Data** | | |
| 5 | `garmin_data` | `data_type`, `day=None`, `end_date=None`, `days=7` (`1..30`) | Detailed single-day (`day`) or multi-day (`end_date` + `days`) records for `sleep`, `hrv`, `weight`, `body_battery_events`, or `body_battery_stress`. |
| | **Activities** | | |
| 6 | `garmin_activities` | `start=0` (`0..10000`), `limit=20` (`1..100`) | Paginated activity list with GPS coordinates, polylines, and location names redacted by default. |
| 7 | `garmin_activity_details` | `activity_id` (positive int) | Full telemetry and summary details for one activity by numeric ID. |
| 8 | `garmin_activity_types` | *(none)* | Garmin activity type IDs and keys (`running`, `cycling`, `strength_training`, etc.). |
| | **Biomarkers & Reports** | | |
| 9 | `garmin_daily_summary` | `day` (`YYYY-MM-DD`, required) | One-day wellness biomarkers: RHR, min/max HR, stress, steps, distance, calories, SpO2, respiration, Body Battery, intensity minutes, floors, and sleep summary. |
| 10 | `garmin_resting_heart_rate` | `end_date=None`, `days=7` (`1..90`) | Daily resting heart rate (RHR) series over `1..90` days. |
| 11 | `garmin_summary_report` | `period="weekly"`, `end_date=None` | Aggregated multi-biomarker and activity summary (`daily`, `weekly`, `biweekly`, or `monthly`) with a 120s in-memory TTL cache. |

**Notes on Personal API behavior:**
- Weekly series in `garmin_metric` aggregate the Personal API's documented daily values into Monday-starting calendar weeks (with the current week ending on `end_date`).
- `body_battery_stress` combines the Personal API's daily Body Battery chart report with the daily stress aggregate.
- All date inputs use strict `YYYY-MM-DD` format; omit `end_date` to default to today.

---

## Security Model

- **Strictly read-only surface:** Zero write endpoints, zero raw API passthrough, zero agent-callable credential or filesystem tools.
- **PII & GPS redaction by default (`GARMIN_REDACT_PII=true`):** Recursively strips GPS coordinates (`startLatitude`, `endLongitude`, polylines), `locationName`, email addresses, full name, birth date, profile image URLs, device serials/IDs, and any token fields.
- **Fail-closed remote authentication:** Streamable HTTP mode refuses to start unless `MCP_AUTH_MODE` is explicitly configured (`github_oidc`, `bearer`, or `both`):
  - `github_oidc` verifies RS256 JWTs against GitHub's JWKS (`https://token.actions.githubusercontent.com/.well-known/jwks`), pinning `iss`, `aud`, `exp`, `nbf`, and `repository` (plus optional `repository_owner`, `ref`, `environment`, and `job_workflow_ref`).
  - `bearer` uses constant-time (`hmac.compare_digest`) comparison, enforces a 32-character minimum secret length, and supports zero-downtime rotation via `MCP_BEARER_TOKEN_SECONDARY`.
- **Transport & input hardening:** Strict ISO date and integer bounds validation, sanitized error responses (`mask_error_details=True`), security headers (`nosniff`, `DENY`, `no-store`, `no-referrer`, `CSP: default-src 'none'`), DNS-rebinding `Host`/`Origin` validation, 64 KiB max request body, and sliding-window rate limiting.

---

## Remote Deployment (Docker / Stateless Streamable HTTP)

The repository includes a hardened, non-root [Dockerfile](Dockerfile) exposing `/mcp` (authenticated) and `/healthz` (unauthenticated health check):

```bash
docker build -t garmin-mcp .
```

### Required Remote Environment Variables

| Variable | Description |
| --- | --- |
| `MCP_TRANSPORT` | `streamable-http` (default in `Dockerfile`) |
| `GARMIN_PERSONAL_API_KEY` | Garmin Connect Personal API key (stored as a secret) |
| `MCP_AUTH_MODE` | `github_oidc`, `bearer`, or `both` |
| `MCP_OIDC_AUDIENCE` | Required for `github_oidc`/`both` (e.g., `https://your-mcp-host.example`) |
| `GITHUB_ALLOWED_REPOS` | Required for `github_oidc`/`both` (comma-separated `owner/repo`) |
| `MCP_BEARER_TOKEN` | Required for `bearer`/`both` (high-entropy secret, `>= 32` chars) |

### Optional Hardening Variables

| Variable | Default | Description |
| --- | --- | --- |
| `MCP_BEARER_TOKEN_SECONDARY` | *(unset)* | Secondary bearer token (`>= 32` chars) for zero-downtime rotation |
| `GITHUB_ALLOWED_OWNERS` | *(unset)* | Comma-separated allowed `repository_owner` claims |
| `GITHUB_ALLOWED_REFS` | *(unset)* | Comma-separated allowed refs (e.g., `refs/heads/main`) |
| `GITHUB_ALLOWED_ENVIRONMENTS` | *(unset)* | Comma-separated allowed GitHub Actions environments |
| `GITHUB_ALLOWED_WORKFLOW_REFS` | *(unset)* | Comma-separated allowed `job_workflow_ref` values |
| `MCP_ALLOWED_HOSTS` | *(unset)* | Comma-separated allowed `Host` header values |
| `MCP_ALLOWED_ORIGINS` | *(unset)* | Comma-separated allowed `Origin` headers (default blocks all browser origins) |
| `MCP_MAX_BODY_BYTES` | `65536` | Maximum HTTP request payload size (64 KiB) |
| `MCP_RATE_LIMIT_REQUESTS` | `60` | Max requests per window per client |
| `MCP_RATE_LIMIT_WINDOW_SECONDS` | `60` | Sliding rate-limit window in seconds |
| `TRUST_PROXY_HEADERS` | `false` (`true` in `Dockerfile`) | Use rightmost `X-Forwarded-For` IP appended by a trusted reverse proxy |
| `TRUST_CLOUDFLARE_HEADERS` | `false` | Use `CF-Connecting-IP` for rate limiting behind Cloudflare |
| `GARMIN_REDACT_PII` | `true` | Strip GPS coordinates, home location, email, device serials, and tokens |
| `MCP_HTTP_PATH` | `/mcp` | Streamable HTTP endpoint path (`GET /healthz` is unauthenticated) |

---

## Publishing to MCP Registries

This repository is pre-configured to publish once to the **Official MCP Registry** (which automatically syndicates to downstream directories such as **PulseMCP**, **Glama**, **LobeHub**, and the **GitHub / VS Code MCP ecosystem**):

- **[server.json](server.json):** Official MCP Registry manifest (`2025-12-11` schema) under `io.github.lokranjanp/garminmcp`, declaring both PyPI (`garminmcplocal` via `uvx`) and GHCR OCI (`ghcr.io/lokranjanp/garminmcp`) packages.
- **Ownership verification markers:**
  - PyPI README marker `<!-- mcp-name: io.github.lokranjanp/garminmcp -->` at the top of this file.
  - OCI image label `io.modelcontextprotocol.server.name="io.github.lokranjanp/garminmcp"` in [Dockerfile](Dockerfile).
- **[glama.json](glama.json):** Maintainer ownership manifest for claiming and managing the listing on [Glama](https://glama.ai/mcp/servers).
- **[.github/workflows/publish.yml](.github/workflows/publish.yml):** Automated tag-driven release pipeline (`v*.*.*`) using **zero static secrets** (OIDC for PyPI Trusted Publishing, `GITHUB_TOKEN` for GHCR, and Sigstore-verified `mcp-publisher` with GitHub OIDC for `registry.modelcontextprotocol.io`).

### Release Checklist

1. **One-time PyPI Trusted Publisher setup:** On [pypi.org](https://pypi.org/manage/account/publishing/), add a pending Trusted Publisher for project `garminmcplocal`, owner `lokranjanp`, repo `garminmcp`, workflow `publish.yml`, environment `pypi`.
2. **Tag and push a release** matching `pyproject.toml` and `server.json`:
   ```bash
   git tag v0.2.1
   git push origin v0.2.1
   ```
   GitHub Actions will validate manifests & tests, publish `garminmcplocal` to PyPI, push multi-arch images to `ghcr.io/lokranjanp/garminmcp:0.2.1`, and publish `server.json` to the Official MCP Registry.
3. **Verify listing:**
   ```bash
   curl "https://registry.modelcontextprotocol.io/v0.1/servers?search=io.github.lokranjanp/garminmcp"
   ```
4. **Claim on Glama:** Sign in with GitHub on [glama.ai/mcp/servers](https://glama.ai/mcp/servers) and run **Claim ownership** (verified via `glama.json`).

---

## Development & Verification

```bash
uv sync --locked --extra dev
uv run ruff check .
uv run pytest -v

# Offline end-to-end smoke test (stdio + Streamable HTTP + auth/header checks)
uv run python scripts/smoke_mcp.py

# Live Garmin Connect smoke test over stdio (payloads never printed to stdout)
GARMIN_PERSONAL_API_KEY=... uv run python scripts/smoke_mcp.py --live
```

## License

Licensed under the [Apache License 2.0](LICENSE).
