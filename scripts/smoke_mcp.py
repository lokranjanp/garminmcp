#!/usr/bin/env python3
"""
End-to-end smoke test for the hardened Garmin MCP server (stdio + local Streamable HTTP).

Designed to run locally or inside GitHub Actions runners. In --live mode, verifies
real Garmin Connect connectivity via GARMIN_PERSONAL_API_KEY without ever printing raw biometric
data, PII, or tokens to stdout.

Usage:
    # Offline smoke test (stdio + 127.0.0.1 Streamable HTTP + auth/header checks)
    uv run python scripts/smoke_mcp.py

    # Live Garmin Connect smoke test over stdio (requires GARMIN_PERSONAL_API_KEY env var)
    GARMIN_PERSONAL_API_KEY=... uv run python scripts/smoke_mcp.py --live
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import time
from datetime import date, timedelta
from pathlib import Path

import anyio
import httpx
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

EXPECTED_TOOLS = {
    "garmin_current_datetime",
    "garmin_user_profile",
    "garmin_user_settings",
    "garmin_metric",
    "garmin_data",
    "garmin_activities",
    "garmin_activity_details",
    "garmin_activity_types",
    "garmin_daily_summary",
    "garmin_resting_heart_rate",
    "garmin_summary_report",
}

FORBIDDEN_TOOLS = {
    "garmin_connect_api",
    "garmin_login",
    "garmin_resume_session",
}

REDACTED_GPS_KEYS = {
    "startLatitude",
    "startLongitude",
    "endLatitude",
    "endLongitude",
    "locationName",
    "geoPolylineDTO",
}


def _find_entrypoint() -> tuple[str, list[str]]:
    exe = shutil.which("garmin-mcp", path=str(Path(sys.executable).parent))
    if exe:
        return exe, []
    return sys.executable, ["-m", "garmin_mcp"]


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


async def smoke_stdio(*, live: bool) -> None:
    command, args = _find_entrypoint()
    env = {
        "PATH": os.environ.get("PATH", ""),
        "MCP_TRANSPORT": "stdio",
        "GARMIN_REDACT_PII": "true",
    }
    if live:
        token = os.environ.get("GARMIN_PERSONAL_API_KEY", "").strip()
        if not token:
            raise RuntimeError("GARMIN_PERSONAL_API_KEY environment variable is required for --live mode")
        env["GARMIN_PERSONAL_API_KEY"] = token
    else:
        env["GARMIN_PERSONAL_API_KEY"] = ""
        env["GARMIN_PERSONAL_API_KEY_FILE"] = ""

    params = StdioServerParameters(command=command, args=args, env=env)
    with anyio.fail_after(90):
        async with stdio_client(params, errlog=sys.stderr) as streams:
            async with ClientSession(
                *streams, read_timeout_seconds=timedelta(seconds=30)
            ) as session:
                init = await session.initialize()
                assert init.serverInfo.name == "Garmin Connect", init.serverInfo.name

                tools_resp = await session.list_tools()
                names = {t.name for t in tools_resp.tools}
                assert names == EXPECTED_TOOLS, f"Unexpected tool set: {sorted(names)}"
                assert names.isdisjoint(FORBIDDEN_TOOLS)
                print(f"[PASS] stdio discovery: {len(names)} read-only tools, 0 forbidden tools")

                dt_res = await session.call_tool("garmin_current_datetime", {})
                assert not dt_res.isError
                dt_payload = json.loads(dt_res.content[0].text)
                assert "date_iso" in dt_payload and "datetime_iso_utc" in dt_payload
                print("[PASS] stdio garmin_current_datetime: valid ISO date/time")

                if not live:
                    return

                # Live Garmin checks — NEVER print raw personal health payloads to stdout
                profile_res = await session.call_tool("garmin_user_profile", {})
                assert not profile_res.isError
                profile_data = json.loads(profile_res.content[0].text)
                assert "error" not in profile_data, (
                    f"garmin_user_profile failed: {profile_data.get('code')}"
                )
                print("[PASS] live garmin_user_profile: authenticated OK (payload redacted)")

                yesterday = (date.today() - timedelta(days=1)).isoformat()
                summary_res = await session.call_tool("garmin_daily_summary", {"day": yesterday})
                assert not summary_res.isError
                summary_data = json.loads(summary_res.content[0].text)
                assert "error" not in summary_data, (
                    f"garmin_daily_summary failed: {summary_data.get('code')}"
                )
                print("[PASS] live garmin_daily_summary: authenticated OK (payload redacted)")

                acts_res = await session.call_tool("garmin_activities", {"start": 0, "limit": 5})
                assert not acts_res.isError
                acts_data = json.loads(acts_res.content[0].text)
                assert isinstance(acts_data, list), "garmin_activities did not return a list"
                for item in acts_data:
                    if isinstance(item, dict):
                        leaked = REDACTED_GPS_KEYS.intersection(item.keys())
                        assert not leaked, f"Sensitive GPS/location keys were not redacted: {leaked}"
                print(
                    f"[PASS] live garmin_activities: OK (count={len(acts_data)}, GPS redacted=True)"
                )

                report_res = await session.call_tool(
                    "garmin_summary_report", {"period": "daily", "end_date": yesterday}
                )
                assert not report_res.isError
                report_data = json.loads(report_res.content[0].text)
                assert "error" not in report_data and report_data.get("report_type") == "daily"
                print("[PASS] live garmin_summary_report: aggregated OK (payload redacted)")


async def smoke_streamable_http() -> None:
    command, args = _find_entrypoint()
    port = _free_port()
    token = secrets.token_urlsafe(36)
    env = {
        "PATH": os.environ.get("PATH", ""),
        "MCP_TRANSPORT": "streamable-http",
        "HOST": "127.0.0.1",
        "PORT": str(port),
        "MCP_AUTH_MODE": "bearer",
        "MCP_BEARER_TOKEN": token,
    }
    proc = subprocess.Popen(
        [command, *args],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    base_url = f"http://127.0.0.1:{port}"
    try:
        deadline = time.time() + 15
        while time.time() < deadline:
            try:
                r = httpx.get(f"{base_url}/healthz", timeout=1.0)
                if r.status_code == 200:
                    break
            except Exception:
                time.sleep(0.1)
        else:
            stderr = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
            raise RuntimeError(f"Streamable HTTP server did not start in time:\n{stderr}")

        health = httpx.get(f"{base_url}/healthz", timeout=2.0)
        assert health.status_code == 200 and health.json() == {"status": "ok"}
        assert health.headers.get("x-content-type-options") == "nosniff"
        assert health.headers.get("x-frame-options") == "DENY"
        assert health.headers.get("cache-control") == "no-store"
        assert "server" not in health.headers
        print("[PASS] http /healthz: 200 OK with hardened security headers")

        unauth = httpx.post(
            f"{base_url}/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            timeout=2.0,
        )
        assert unauth.status_code == 401
        print("[PASS] http /mcp unauthenticated: rejected with 401")

        bad_origin = httpx.post(
            f"{base_url}/mcp",
            headers={
                "Authorization": f"Bearer {token}",
                "Origin": "https://evil.example",
            },
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            timeout=2.0,
        )
        assert bad_origin.status_code == 403
        print("[PASS] http /mcp cross-origin: rejected with 403")

        transport = StreamableHttpTransport(
            url=f"{base_url}/mcp",
            headers={"Authorization": f"Bearer {token}"},
        )
        async with Client(transport) as mcp_client:
            tools = await mcp_client.list_tools()
            names = {t.name for t in tools}
            assert names == EXPECTED_TOOLS
            res = await mcp_client.call_tool("garmin_current_datetime", {})
            payload = json.loads(res.content[0].text)
            assert "date_iso" in payload
        print("[PASS] http /mcp authenticated: 11 tools discovered + garmin_current_datetime OK")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def main() -> int:
    parser = argparse.ArgumentParser(description="Smoke test Garmin MCP over stdio and HTTP.")
    parser.add_argument(
        "--live",
        action="store_true",
        help="Also exercise live Garmin Connect tools using GARMIN_PERSONAL_API_KEY (payloads redacted)",
    )
    args = parser.parse_args()

    asyncio.run(smoke_stdio(live=args.live))
    if not args.live:
        asyncio.run(smoke_streamable_http())
    print("All MCP smoke checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
