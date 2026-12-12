"""Offline functional and stdio smoke tests for the hardened Garmin MCP server."""

import asyncio
import json
import logging
import shutil
import sys
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

import anyio
import httpx
import pytest
from fastmcp import Client
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from garmin_mcp import server
from garmin_mcp.personal_api import BASE_URL, PROFILE_PATH, TOKEN_PATH, PersonalApiClient


def test_personal_api_key_exchange_and_401_recovery():
    requests = []
    responses = iter(
        [
            (200, "first.bearer.token"),
            (401, ""),
            (200, "next.bearer.token"),
            (200, '{"timeZone":"Asia/Kolkata"}'),
            (200, '{"timeZone":"Asia/Kolkata"}'),
        ]
    )

    def respond(request):
        requests.append((request.method, str(request.url), request.headers["Authorization"]))
        status, body = next(responses)
        return httpx.Response(status, text=body)

    client = PersonalApiClient("test-key", timeout=5, transport=httpx.MockTransport(respond))
    try:
        assert client.connectapi(PROFILE_PATH) == {"timeZone": "Asia/Kolkata"}
        assert client.connectapi(PROFILE_PATH) == {"timeZone": "Asia/Kolkata"}
    finally:
        client.close()

    assert requests == [
        ("POST", BASE_URL + TOKEN_PATH, "ApiKey test-key"),
        ("GET", BASE_URL + PROFILE_PATH, "Bearer first.bearer.token"),
        ("POST", BASE_URL + TOKEN_PATH, "ApiKey test-key"),
        ("GET", BASE_URL + PROFILE_PATH, "Bearer next.bearer.token"),
        ("GET", BASE_URL + PROFILE_PATH, "Bearer next.bearer.token"),
    ]


def test_sleep_range_uses_personal_api_dates_and_preserves_the_report_shape():
    upstream = Mock()
    upstream.connectapi.return_value = [
        {"id": 17, "calendarDate": "2026-02-01", "sleepStartTimestampGMT": 1769893200000},
        {"id": 0, "calendarDate": "2026-02-02"},
    ]
    mcp_srv, _ = make_test_server(upstream)
    result = call_tool(
        mcp_srv, "garmin_data", {"data_type": "sleep", "end_date": "2026-02-02", "days": 2}
    )
    assert result == [
        {
            "daily_sleep_dto": {
                "id": 17,
                "calendar_date": "2026-02-01",
                "sleep_start_timestamp_gmt": 1769893200000,
            }
        }
    ]
    upstream.connectapi.assert_called_once_with(
        "/sleep-service/sleep/dailySleepSummariesByDate",
        params={"startDate": "2026-02-01", "endDate": "2026-02-02"},
    )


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

REMOVED_DANGEROUS_TOOLS = {
    "garmin_connect_api",
    "garmin_login",
    "garmin_resume_session",
}


@pytest.mark.parametrize("entrypoint", ["garminmcplocal", "console", "module"])
@pytest.mark.parametrize("legacy_env", [False, True])
def test_stdio_discovery_and_date_helper(entrypoint, legacy_env, tmp_path, caplog):
    # Make optional libraries unavailable even when installed on the developer's machine.
    blockers = tmp_path / "blocked_modules"
    blockers.mkdir()
    for module in ("numpy", "matplotlib", "lida"):
        (blockers / f"{module}.py").write_text(
            f'raise ImportError("{module} is not a Garmin MCP dependency")\n'
        )

    env = {
        "PYTHONPATH": str(blockers),
        "GARMIN_EMAIL": "",
        "GARMIN_PASSWORD": "",
        "GARMIN_PERSONAL_API_KEY": "",
        "GARMIN_PERSONAL_API_KEY_FILE": str(tmp_path / "missing_key"),
    }
    if legacy_env:
        env.update(
            {
                "SMTP_HOST": "smtp.example.invalid",
                "SMTP_USER": "unused",
                "SMTP_PASSWORD": "unused",
                "SMTP_TO": "unused@example.invalid",
                "LLM_API_KEY": "unused",
                "LLM_API_BASE": "http://127.0.0.1:1/v1",
                "OUTPUT_DIR": str(tmp_path / "unused_output"),
            }
        )

    if entrypoint == "garminmcplocal":
        command = shutil.which("garminmcplocal", path=str(Path(sys.executable).parent))
        assert command is not None, "Install the project before running the tests"
        args = []
    elif entrypoint == "console":
        command = shutil.which("garmin-mcp", path=str(Path(sys.executable).parent))
        assert command is not None, "Install the project before running the tests"
        args = []
    else:
        command, args = sys.executable, ["-m", "garmin_mcp"]

    parameters = StdioServerParameters(command=command, args=args, env=env, cwd=tmp_path)

    async def smoke_test():
        with anyio.fail_after(30):
            async with stdio_client(parameters, errlog=sys.stderr) as streams:
                async with ClientSession(
                    *streams, read_timeout_seconds=timedelta(seconds=10)
                ) as session:
                    initialized = await session.initialize()
                    assert initialized.serverInfo.name == "Garmin Connect"
                    tools = await session.list_tools()
                    tool_names = {tool.name for tool in tools.tools}
                    assert tool_names == EXPECTED_TOOLS
                    assert len(tools.tools) == 11
                    assert tool_names.isdisjoint(REMOVED_DANGEROUS_TOOLS)
                    result = await session.call_tool("garmin_current_datetime", {})
                    assert not result.isError
                    payload = json.loads(result.content[0].text)
                    local = datetime.fromisoformat(payload["datetime_iso_local"])
                    utc = datetime.fromisoformat(payload["datetime_iso_utc"])
                    assert payload["date_iso"] == local.date().isoformat()
                    assert utc.utcoffset() == timedelta(0)

    with caplog.at_level(logging.ERROR, logger="mcp.client.stdio"):
        asyncio.run(smoke_test())

    # The stdio client logs invalid stdout frames, including stray startup messages.
    assert not [record for record in caplog.records if record.name == "mcp.client.stdio"]
    assert not (tmp_path / "missing_session").exists()
    assert not (tmp_path / "unused_output").exists()


def make_test_server(mock_client, *, cache_ttl: int = 120):
    manager = server.GarminSessionManager(remote=True, cache_ttl_seconds=cache_ttl)
    manager._client = mock_client
    return server.create_server(remote=True, session_manager=manager), manager


def call_tool(mcp_instance, name, arguments):
    async def call():
        async with Client(mcp_instance) as client:
            result = await client.call_tool(name, arguments)
            return json.loads(result.content[0].text)

    return asyncio.run(call())


def test_activities_preserve_response_pagination_and_redact_gps():
    activities = [
        {
            "activityId": 42,
            "activityName": "Morning run",
            "startLatitude": 37.7749,
            "startLongitude": -122.4194,
            "locationName": "Home Street",
            "deviceId": "DEV-99999",
        }
    ]
    client = Mock()
    client.connectapi.return_value = {"activities": activities}
    mcp_srv, _ = make_test_server(client)

    result = call_tool(mcp_srv, "garmin_activities", {"start": 5, "limit": 2})

    assert result == [{"activityId": 42, "activityName": "Morning run"}]
    client.connectapi.assert_called_once_with(
        "/activitylist-service/activities/search/activities",
        params={"start": "5", "limit": "2"},
    )


def test_summary_report_aggregates_and_caches_mocked_garmin_data():
    day = "2026-02-01"
    responses = {
        "/usersummary-service/usersummary/daily": {
            "restingHeartRate": 50,
            "averageStressLevel": 30,
        },
        f"/usersummary-service/stats/steps/daily/{day}/{day}": [
            {"calendarDate": day, "totalSteps": 6000, "totalDistance": 4500}
        ],
        f"/usersummary-service/stats/stress/daily/{day}/{day}": [
            {"calendarDate": day, "values": {"overallStressLevel": 30}}
        ],
        "/sleep-service/sleep/dailySleepSummariesByDate": [
            {"calendarDate": day, "sleepScores": {"overall": {"value": 80}}}
        ],
        f"/hrv-service/hrv/daily/{day}/{day}": {
            "hrvSummaries": [{"calendarDate": day, "lastNightAvg": 55}],
        },
        f"/usersummary-service/stats/hydration/daily/{day}/{day}": [
            {"calendarDate": day, "valueInML": 2000}
        ],
        "/usersummary-service/v2/dailysummaries": {
            "data": [{"calendarDate": day, "intensityMinutes": {"moderate": 20, "vigorous": 10}}],
        },
        f"/weight-service/weight/all/{day}/{day}": [{"calendarDate": day, "weight": 70000}],
    }
    activities = [
        {
            "activityId": 42,
            "activityName": "Strength",
            "startTimeLocal": "2026-02-01 09:00:00",
            "activityType": {"typeKey": "strength_training"},
            "duration": 1800,
            "calories": 200,
        },
        {"startTimeLocal": "2026-01-31 09:00:00"},
    ]
    responses["/activitylist-service/activities/search/activities"] = activities
    client = Mock()
    client.connectapi.side_effect = lambda path, **params: responses[path]
    mcp_srv, _ = make_test_server(client)

    result = call_tool(
        mcp_srv, "garmin_summary_report", {"period": "daily", "end_date": "2026-02-01"}
    )

    assert result["period"] == {"start": "2026-02-01", "end": "2026-02-01", "days": 1}
    assert result["report_type"] == "daily"
    assert result["heart_rate"]["resting_hr_avg"] == 50
    assert result["hrv"]["avg_nightly_hrv"] == 55
    assert result["steps"] == {
        "total_steps": 6000,
        "avg_daily_steps": 6000,
        "total_distance_km": 4.5,
    }
    assert result["sleep"]["avg_sleep_score"] == 80
    assert result["weight"]["latest_weight_g"] == 70000
    assert result["activities"]["total_count"] == 1
    assert result["strength_training"]["total_duration_min"] == 30
    client.connectapi.assert_any_call(
        "/usersummary-service/usersummary/daily",
        params={"calendarDate": "2026-02-01"},
    )

    # Second call for the same date range should hit the TTL cache without extra Garmin calls
    call_count_before = client.connectapi.call_count
    cached_result = call_tool(
        mcp_srv, "garmin_summary_report", {"period": "daily", "end_date": "2026-02-01"}
    )
    assert cached_result == result
    assert client.connectapi.call_count == call_count_before


def test_all_tools_expose_read_only_mcp_annotations():
    async def list_tools():
        async with Client(server.create_server(remote=True)) as client:
            return await client.list_tools()

    tools = asyncio.run(list_tools())
    assert {tool.name for tool in tools} == EXPECTED_TOOLS
    for tool in tools:
        assert tool.title, f"{tool.name} is missing a human-readable title"
        assert tool.annotations is not None, f"{tool.name} is missing MCP ToolAnnotations"
        assert tool.annotations.readOnlyHint is True, tool.name
        assert tool.annotations.destructiveHint is False, tool.name
        assert tool.annotations.idempotentHint is True, tool.name
        expected_open_world = tool.name != "garmin_current_datetime"
        assert tool.annotations.openWorldHint is expected_open_world, tool.name


def test_mcp_registry_manifests_are_aligned():
    repo_root = Path(__file__).resolve().parent.parent
    server_manifest = json.loads((repo_root / "server.json").read_text(encoding="utf-8"))
    glama_manifest = json.loads((repo_root / "glama.json").read_text(encoding="utf-8"))
    pyproject_text = (repo_root / "pyproject.toml").read_text(encoding="utf-8")
    readme_text = (repo_root / "README.md").read_text(encoding="utf-8")
    dockerfile_text = (repo_root / "Dockerfile").read_text(encoding="utf-8")

    server_name = server_manifest["name"]
    version = server_manifest["version"]
    assert server_name == "io.github.lokranjanp/garminmcp"
    assert 1 <= len(server_manifest["description"]) <= 100
    assert f'version = "{version}"' in pyproject_text
    assert 'name = "garminmcplocal"' in pyproject_text
    assert 'garminmcplocal = "garmin_mcp.server:run"' in pyproject_text
    assert 'license = "Apache-2.0"' in pyproject_text

    pypi_pkg = next(p for p in server_manifest["packages"] if p["registryType"] == "pypi")
    assert pypi_pkg["identifier"] == "garminmcplocal"
    assert pypi_pkg["version"] == version

    oci_pkg = next(p for p in server_manifest["packages"] if p["registryType"] == "oci")
    assert oci_pkg["identifier"] == f"ghcr.io/lokranjanp/garminmcp:{version}"
    assert "version" not in oci_pkg

    assert f"mcp-name: {server_name}" in readme_text
    assert f'io.modelcontextprotocol.server.name="{server_name}"' in dockerfile_text
    assert "lokranjanp" in glama_manifest["maintainers"]

