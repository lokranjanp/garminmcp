"""
Garmin MCP server: hardened read-only tools to pull metrics from Garmin Connect via garth.

Supports:
  - Local stdio transport (default, MCP_TRANSPORT=stdio)
  - Remote stateless Streamable HTTP transport (MCP_TRANSPORT=streamable-http) with
    fail-closed GitHub OIDC JWT / Bearer authentication and HTTP security middleware
    for Cloudflare / cloud container deployments.

Garmin auth priority:
  1. Existing authenticated client in memory.
  2. GARTH_TOKEN env var (base64 token bundle from garth.client.dumps(); recommended
     for remote deployments — works with MFA and writes no files to disk).
  3. GARTH_SESSION_PATH directory (or ~/.garth in stdio mode only).
  4. GARMIN_EMAIL / GARMIN_PASSWORD (stdio mode only, unless GARMIN_ALLOW_PASSWORD_LOGIN=true).
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from collections.abc import Callable, Mapping
from datetime import date, datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote

import anyio
from fastmcp import FastMCP
from fastmcp.server.auth.providers.jwt import TokenVerifier
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from .security import (
    _parse_bool,
    apply_http_security_middleware,
    build_auth_provider_from_env,
)
from .serializers import serialize_payload

logger = logging.getLogger(__name__)

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

DEFAULT_GARMIN_TIMEOUT_SECONDS = 15
DEFAULT_SUMMARY_CACHE_TTL_SECONDS = 120
MAX_SUMMARY_CACHE_ENTRIES = 32

MAX_METRIC_COUNT = 90
MAX_DATA_DAYS = 30
MAX_RHR_DAYS = 90
MAX_ACTIVITY_START = 10_000
MAX_ACTIVITY_LIMIT = 100
MAX_ACTIVITY_ID = (1 << 63) - 1

_METRIC_MAP: dict[tuple[str, str], tuple[str, str]] = {
    ("steps", "daily"): ("garth.DailySteps", "list"),
    ("steps", "weekly"): ("garth.WeeklySteps", "list"),
    ("sleep", "daily"): ("garth.DailySleep", "list"),
    ("stress", "daily"): ("garth.DailyStress", "list"),
    ("stress", "weekly"): ("garth.WeeklyStress", "list"),
    ("hydration", "daily"): ("garth.DailyHydration", "list"),
    ("intensity_minutes", "daily"): ("garth.DailyIntensityMinutes", "list"),
    ("intensity_minutes", "weekly"): ("garth.WeeklyIntensityMinutes", "list"),
    ("hrv", "daily"): ("garth.DailyHRV", "list"),
}

_DATA_CLASS_MAP: dict[str, str] = {
    "sleep": "SleepData",
    "hrv": "HRVData",
    "weight": "WeightData",
}

_SUMMARY_PERIOD_DAYS: dict[str, int] = {
    "daily": 1,
    "weekly": 7,
    "biweekly": 14,
    "monthly": 30,
}


class GarminAuthError(RuntimeError):
    """Raised when Garmin Connect authentication is missing or fails."""


class InputValidationError(ValueError):
    """Raised when a tool argument fails strict security or bounds validation."""


def _should_redact_pii() -> bool:
    return _parse_bool(os.environ.get("GARMIN_REDACT_PII"), default=True)


def _error_json(code: str, message: str) -> str:
    return json.dumps({"error": message, "code": code})


def _safe_error(code: str, message: str, exc: Exception) -> str:
    """Log exception type server-side without sensitive payloads and return a generic error."""
    logger.warning("Garmin tool error [%s]: %s", code, type(exc).__name__)
    return _error_json(code, message)


def _parse_iso_date(
    value: str | None,
    *,
    field: str,
    required: bool = False,
) -> date | None:
    if value is None:
        if required:
            raise InputValidationError(f"'{field}' is required and must be in YYYY-MM-DD format")
        return None
    if not isinstance(value, str) or not _ISO_DATE_RE.fullmatch(value):
        raise InputValidationError(f"'{field}' must be an exact YYYY-MM-DD date")
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise InputValidationError(f"'{field}' is not a valid calendar date") from exc


def _validate_int_range(
    value: Any,
    *,
    field: str,
    minimum: int,
    maximum: int,
) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise InputValidationError(f"'{field}' must be an integer")
    if value < minimum or value > maximum:
        raise InputValidationError(
            f"'{field}' must be between {minimum} and {maximum}"
        )
    return value


def _resolve_garth_class(dotted: str) -> Any:
    """Resolve 'garth.ClassName' from the static allowlist to the actual class object."""
    import garth as _g

    _, cls_name = dotted.split(".", 1)
    return getattr(_g, cls_name)


def _save_session_restricted(client: Any, session_path: str) -> None:
    """Persist garth session files with owner-only filesystem permissions (0700 / 0600)."""
    expanded = os.path.expanduser(session_path)
    os.makedirs(expanded, mode=0o700, exist_ok=True)
    os.chmod(expanded, 0o700)
    client.dump(expanded)
    for filename in ("oauth1_token.json", "oauth2_token.json"):
        filepath = os.path.join(expanded, filename)
        if os.path.isfile(filepath):
            os.chmod(filepath, 0o600)


class GarminSessionManager:
    """
    Thread-safe, instance-scoped Garmin Connect session manager.

    Avoids mutating garth's process-wide singleton client and serializes calls so
    garth's synchronous HTTP session and OAuth2 token refresh cannot race across
    concurrent requests.
    """

    def __init__(
        self,
        *,
        remote: bool = False,
        timeout: int = DEFAULT_GARMIN_TIMEOUT_SECONDS,
        cache_ttl_seconds: int = DEFAULT_SUMMARY_CACHE_TTL_SECONDS,
    ) -> None:
        self._remote = remote
        self._timeout = timeout
        self._cache_ttl_seconds = cache_ttl_seconds
        self._lock = threading.RLock()
        self._client: Any = None
        self._display_name: str | None = None
        self._summary_cache: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}

    def reset(self) -> None:
        with self._lock:
            self._client = None
            self._display_name = None
            self._summary_cache.clear()

    def clear_caches(self) -> None:
        with self._lock:
            self._summary_cache.clear()

    def _authenticate_unlocked(self) -> Any:
        if self._client is not None and getattr(self._client, "oauth1_token", None):
            return self._client

        import garth as _g

        # Create an isolated Client instance; avoid letting GARTH_HOME and GARTH_TOKEN collide.
        token_b64 = os.environ.get("GARTH_TOKEN", "").strip()
        if self._client is None:
            if token_b64 and os.environ.get("GARTH_HOME"):
                raise GarminAuthError("GARTH_TOKEN and GARTH_HOME cannot both be set")
            try:
                client = _g.Client()
                client.configure(timeout=self._timeout)
                self._client = client
            except Exception as exc:
                raise GarminAuthError("Failed to initialize Garmin client") from exc

        client = self._client
        if getattr(client, "oauth1_token", None):
            return client

        # 1. Explicit in-memory base64 token bundle (preferred for remote/Cloudflare)
        if token_b64:
            try:
                client.loads(token_b64)
            except Exception as exc:
                raise GarminAuthError("Failed to load GARTH_TOKEN bundle") from exc
            if getattr(client, "oauth1_token", None):
                return client

        # 2. Saved session directory (explicit GARTH_SESSION_PATH; ~/.garth only in stdio mode)
        session_path_env = os.environ.get("GARTH_SESSION_PATH", "").strip()
        session_path = (
            session_path_env
            if session_path_env
            else ("" if self._remote else os.path.expanduser("~/.garth"))
        )
        if session_path and os.path.isdir(os.path.expanduser(session_path)):
            try:
                client.load(os.path.expanduser(session_path))
                if getattr(client, "oauth1_token", None):
                    return client
            except Exception:
                logger.warning("Failed to resume Garmin session from configured directory")

        # 3. Password login: disabled by default in remote mode to encourage MFA + GARTH_TOKEN
        allow_password = (not self._remote) or _parse_bool(
            os.environ.get("GARMIN_ALLOW_PASSWORD_LOGIN"), default=False
        )
        email = os.environ.get("GARMIN_EMAIL", "").strip()
        password = os.environ.get("GARMIN_PASSWORD", "")
        if allow_password and email and password:
            try:
                client.login(email, password)
            except Exception as exc:
                raise GarminAuthError("Garmin credential login failed") from exc
            if not self._remote and session_path:
                try:
                    _save_session_restricted(client, session_path)
                except Exception:
                    logger.warning("Failed to save Garmin session locally")
            return client

        raise GarminAuthError(
            "Garmin authentication is not configured. Set GARTH_TOKEN (recommended for remote) "
            "or GARTH_SESSION_PATH."
        )

    def ensure_client(self) -> Any:
        with self._lock:
            return self._authenticate_unlocked()

    def get_encoded_display_name(self, client: Any) -> str:
        """Return URL-encoded Garmin display name scoped to this session manager."""
        with self._lock:
            if self._display_name is None:
                name: str | None = None
                try:
                    from garth import UserProfile

                    profile = UserProfile.get(client=client)
                    name = getattr(profile, "display_name", None) or getattr(
                        profile, "userName", None
                    )
                except Exception:
                    name = None
                if not name:
                    name = getattr(client, "username", None)
                if not name or not isinstance(name, str):
                    raise GarminAuthError("Unable to resolve Garmin display name")
                self._display_name = name
            return quote(self._display_name, safe="")

    def run_with_client(self, fn: Callable[[Any], Any]) -> Any:
        with self._lock:
            client = self._authenticate_unlocked()
            return fn(client)

    def get_cached_summary(self, start_iso: str, end_iso: str) -> dict[str, Any] | None:
        if self._cache_ttl_seconds <= 0:
            return None
        key = (start_iso, end_iso)
        now = time.monotonic()
        with self._lock:
            entry = self._summary_cache.get(key)
            if entry is None:
                return None
            expires_at, payload = entry
            if now >= expires_at:
                del self._summary_cache[key]
                return None
            return payload

    def set_cached_summary(self, start_iso: str, end_iso: str, payload: dict[str, Any]) -> None:
        if self._cache_ttl_seconds <= 0:
            return
        key = (start_iso, end_iso)
        now = time.monotonic()
        with self._lock:
            if len(self._summary_cache) >= MAX_SUMMARY_CACHE_ENTRIES:
                # Drop expired entries first, then oldest entry
                expired = [k for k, (exp, _) in self._summary_cache.items() if now >= exp]
                for k in expired:
                    del self._summary_cache[k]
                if len(self._summary_cache) >= MAX_SUMMARY_CACHE_ENTRIES:
                    oldest_key = min(self._summary_cache, key=lambda k: self._summary_cache[k][0])
                    del self._summary_cache[oldest_key]
            self._summary_cache[key] = (now + self._cache_ttl_seconds, payload)


def _safe_call(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    try:
        return fn(*args, **kwargs)
    except Exception:
        return None


def _avg(values: list[Any]) -> float | None:
    clean = [v for v in values if v is not None]
    return round(sum(clean) / len(clean), 1) if clean else None


def _collect_period_summary(
    manager: GarminSessionManager,
    client: Any,
    start_date: date,
    end_date: date,
) -> dict[str, Any]:
    cached = manager.get_cached_summary(start_date.isoformat(), end_date.isoformat())
    if cached is not None:
        return dict(cached)

    from garth import (
        DailyHRV,
        DailyHydration,
        DailyIntensityMinutes,
        DailySleep,
        DailySteps,
        DailyStress,
        WeightData,
    )

    num_days = (end_date - start_date).days + 1
    encoded_display = manager.get_encoded_display_name(client)

    daily_summaries = []
    for i in range(num_days):
        d = start_date + timedelta(days=i)
        ds = _safe_call(
            client.connectapi,
            f"/usersummary-service/usersummary/daily/{encoded_display}",
            params={"calendarDate": d.isoformat()},
        )
        if isinstance(ds, dict):
            daily_summaries.append(ds)

    rhr_vals = [s.get("restingHeartRate") for s in daily_summaries]
    hr_min_vals = [s.get("minHeartRate") for s in daily_summaries]
    hr_max_vals = [s.get("maxHeartRate") for s in daily_summaries]
    spo2_avg_vals = [s.get("averageSpo2") for s in daily_summaries]
    spo2_low_vals = [s.get("lowestSpo2") for s in daily_summaries]
    resp_avg_vals = [s.get("avgWakingRespirationValue") for s in daily_summaries]
    resp_low_vals = [s.get("lowestRespirationValue") for s in daily_summaries]
    resp_high_vals = [s.get("highestRespirationValue") for s in daily_summaries]
    cal_total = [s.get("totalKilocalories") for s in daily_summaries]
    cal_active = [s.get("activeKilocalories") for s in daily_summaries]
    stress_avg_vals = [s.get("averageStressLevel") for s in daily_summaries]
    bb_high_vals = [s.get("bodyBatteryHighestValue") for s in daily_summaries]
    bb_low_vals = [s.get("bodyBatteryLowestValue") for s in daily_summaries]

    steps = _safe_call(DailySteps.list, end=end_date, period=num_days, client=client) or []
    stress = _safe_call(DailyStress.list, end=end_date, period=num_days, client=client) or []
    sleep = _safe_call(DailySleep.list, end=end_date, period=num_days, client=client) or []
    hrv = _safe_call(DailyHRV.list, end=end_date, period=min(num_days, 28), client=client) or []
    hydration = _safe_call(DailyHydration.list, end=end_date, period=num_days, client=client) or []
    intensity = (
        _safe_call(DailyIntensityMinutes.list, end=end_date, period=num_days, client=client) or []
    )
    weights = _safe_call(WeightData.list, end=end_date, days=num_days, client=client) or []

    total_steps = sum(s.total_steps for s in steps if s.total_steps)
    total_distance_m = sum(s.total_distance for s in steps if s.total_distance)
    sleep_scores = [s.value for s in sleep if s.value is not None]
    hrv_avgs = [h.last_night_avg for h in hrv if h.last_night_avg is not None]
    hydration_ml = [h.value_in_ml for h in hydration if h.value_in_ml is not None]
    moderate_mins = sum(i.moderate_value or 0 for i in intensity)
    vigorous_mins = sum(i.vigorous_value or 0 for i in intensity)

    activities_raw = _safe_call(
        client.connectapi,
        "/activitylist-service/activities/search/activities",
        params={"start": "0", "limit": "200"},
    )
    activities_in_range = []
    strength_activities = []
    if isinstance(activities_raw, list):
        start_iso = start_date.isoformat()
        end_iso = end_date.isoformat()
        for a in activities_raw:
            a_start = a.get("startTimeLocal", "")
            if isinstance(a_start, str) and start_iso <= a_start[:10] <= end_iso:
                activities_in_range.append(a)
                a_type = (a.get("activityType", {}) or {}).get("typeKey", "")
                if "strength" in a_type.lower():
                    strength_activities.append(a)

    type_counts: dict[str, int] = {}
    for a in activities_in_range:
        t = (a.get("activityType", {}) or {}).get("typeKey", "unknown")
        type_counts[t] = type_counts.get(t, 0) + 1

    strength_details = []
    for sa in strength_activities:
        strength_details.append({
            "activity_id": sa.get("activityId"),
            "name": sa.get("activityName"),
            "date": (sa.get("startTimeLocal") or "")[:10],
            "duration_min": round(sa.get("duration", 0) / 60, 1),
            "calories": sa.get("calories"),
            "avg_hr": sa.get("averageHR"),
            "max_hr": sa.get("maxHR"),
        })

    weight_entries = [{"date": w.calendar_date.isoformat(), "weight_g": w.weight} for w in weights]

    summary = {
        "period": {"start": start_date.isoformat(), "end": end_date.isoformat(), "days": num_days},
        "heart_rate": {
            "resting_hr_avg": _avg(rhr_vals),
            "hr_min": min((v for v in hr_min_vals if v), default=None),
            "hr_max": max((v for v in hr_max_vals if v), default=None),
        },
        "hrv": {
            "avg_nightly_hrv": _avg(hrv_avgs),
            "min_nightly_hrv": min(hrv_avgs, default=None),
            "max_nightly_hrv": max(hrv_avgs, default=None),
        },
        "stress": {
            "avg_stress_level": _avg(stress_avg_vals),
            "daily_stress_levels": [
                {"date": s.calendar_date.isoformat(), "level": s.overall_stress_level}
                for s in stress
            ],
        },
        "sleep": {
            "avg_sleep_score": _avg(sleep_scores),
            "min_sleep_score": min(sleep_scores, default=None),
            "max_sleep_score": max(sleep_scores, default=None),
        },
        "spo2": {
            "avg_spo2": _avg(spo2_avg_vals),
            "lowest_spo2": min((v for v in spo2_low_vals if v), default=None),
        },
        "respiration": {
            "avg_waking_respiration": _avg(resp_avg_vals),
            "lowest_respiration": min((v for v in resp_low_vals if v), default=None),
            "highest_respiration": max((v for v in resp_high_vals if v), default=None),
        },
        "body_battery": {
            "avg_highest": _avg(bb_high_vals),
            "avg_lowest": _avg(bb_low_vals),
        },
        "steps": {
            "total_steps": total_steps,
            "avg_daily_steps": round(total_steps / num_days) if num_days else 0,
            "total_distance_km": round(total_distance_m / 1000, 1) if total_distance_m else 0,
        },
        "hydration": {
            "avg_daily_ml": _avg(hydration_ml),
        },
        "intensity_minutes": {
            "total_moderate": moderate_mins,
            "total_vigorous": vigorous_mins,
            "total_combined": moderate_mins + vigorous_mins,
        },
        "calories": {
            "avg_daily_total": _avg(cal_total),
            "avg_daily_active": _avg(cal_active),
        },
        "weight": {
            "entries": weight_entries,
            "latest_weight_g": weight_entries[-1]["weight_g"] if weight_entries else None,
        },
        "activities": {
            "total_count": len(activities_in_range),
            "by_type": type_counts,
            "total_duration_min": round(
                sum(a.get("duration", 0) for a in activities_in_range) / 60, 1
            ),
            "total_calories": round(sum(a.get("calories", 0) or 0 for a in activities_in_range)),
        },
        "strength_training": {
            "session_count": len(strength_activities),
            "sessions": strength_details,
            "total_duration_min": round(sum(s["duration_min"] for s in strength_details), 1),
            "total_calories": sum(s["calories"] or 0 for s in strength_details),
        },
    }
    manager.set_cached_summary(start_date.isoformat(), end_date.isoformat(), summary)
    return dict(summary)


def create_server(
    *,
    auth: TokenVerifier | None = None,
    remote: bool = False,
    session_manager: GarminSessionManager | None = None,
) -> FastMCP:
    """Create a hardened read-only Garmin Connect FastMCP server instance."""
    manager = session_manager or GarminSessionManager(remote=remote)

    server = FastMCP(
        "Garmin Connect",
        instructions=(
            "Read-only Garmin Connect health and activity metrics via garth. "
            "Garmin authentication is configured server-side via GARTH_TOKEN or GARTH_SESSION_PATH."
        ),
        auth=auth,
        mask_error_details=True,
        strict_input_validation=True,
    )

    @server.custom_route("/healthz", methods=["GET"])
    async def healthz(request: Request) -> Response:
        return JSONResponse({"status": "ok"})

    # ═══════════════════════════════════════════════════════════════════════
    # 1. Date/time (no auth required)
    # ═══════════════════════════════════════════════════════════════════════

    @server.tool()
    async def garmin_current_datetime() -> str:
        """
        Return current date and time variables (local and UTC). Use for building date ranges
        or passing today's date to other Garmin tools (e.g. YYYY-MM-DD for day/sleep/weight).
        """
        now_utc = datetime.now(timezone.utc)
        now_local = datetime.now().astimezone()
        return json.dumps({
            "date_iso": now_local.date().isoformat(),
            "datetime_iso_local": now_local.isoformat(),
            "datetime_iso_utc": now_utc.isoformat(),
            "year": now_local.year,
            "month": now_local.month,
            "day": now_local.day,
            "weekday": now_local.strftime("%A"),
            "timezone": str(now_local.tzinfo),
        }, indent=2)

    # ═══════════════════════════════════════════════════════════════════════
    # 2. User profile / settings
    # ═══════════════════════════════════════════════════════════════════════

    @server.tool()
    async def garmin_user_profile() -> str:
        """Get the current user's Garmin Connect profile (display name, timezone, etc.)."""
        def _fetch(client: Any) -> Any:
            from garth import UserProfile

            return UserProfile.get(client=client)

        try:
            profile = await anyio.to_thread.run_sync(manager.run_with_client, _fetch)
        except GarminAuthError as exc:
            return _safe_error("auth_error", "Garmin authentication failed", exc)
        except Exception as exc:
            return _safe_error("upstream_error", "Failed to fetch Garmin user profile", exc)
        return serialize_payload(profile, redact_pii=_should_redact_pii())

    @server.tool()
    async def garmin_user_settings() -> str:
        """Get the current user's Garmin Connect settings (units, preferences, etc.)."""
        def _fetch(client: Any) -> Any:
            try:
                from garth import UserSettings

                return UserSettings.get(client=client)
            except Exception:
                return client.connectapi("/userprofile-service/usersettings")

        try:
            settings = await anyio.to_thread.run_sync(manager.run_with_client, _fetch)
        except GarminAuthError as exc:
            return _safe_error("auth_error", "Garmin authentication failed", exc)
        except Exception as exc:
            return _safe_error("upstream_error", "Failed to fetch Garmin user settings", exc)
        return serialize_payload(settings, redact_pii=_should_redact_pii())

    # ═══════════════════════════════════════════════════════════════════════
    # 3. garmin_metric – consolidated daily/weekly stats
    # ═══════════════════════════════════════════════════════════════════════

    @server.tool()
    async def garmin_metric(
        metric: str,
        period: str = "daily",
        end_date: str | None = None,
        count: int = 7,
    ) -> str:
        """
        Fetch daily or weekly stat series from Garmin Connect.

        metric: "steps", "sleep", "stress", "hydration", "intensity_minutes", or "hrv".
        period: "daily" (default) or "weekly".
        end_date: YYYY-MM-DD (defaults to today/this week).
        count: number of days or weeks to fetch (1..90, default 7).
        """
        try:
            key = (metric.lower().strip(), period.lower().strip())
            if key not in _METRIC_MAP:
                valid = sorted({f"{m}/{p}" for m, p in _METRIC_MAP})
                raise InputValidationError(
                    f"Unknown metric/period '{metric}/{period}'. Valid: {valid}"
                )
            parsed_end = _parse_iso_date(end_date, field="end_date")
            validated_count = _validate_int_range(
                count, field="count", minimum=1, maximum=MAX_METRIC_COUNT
            )
        except InputValidationError as exc:
            return _error_json("invalid_input", str(exc))

        cls_path, method = _METRIC_MAP[key]
        end_iso = parsed_end.isoformat() if parsed_end else None

        def _fetch(client: Any) -> Any:
            cls = _resolve_garth_class(cls_path)
            return getattr(cls, method)(end=end_iso, period=validated_count, client=client)

        try:
            data = await anyio.to_thread.run_sync(manager.run_with_client, _fetch)
        except GarminAuthError as exc:
            return _safe_error("auth_error", "Garmin authentication failed", exc)
        except Exception as exc:
            return _safe_error("upstream_error", "Failed to fetch Garmin metric data", exc)
        return serialize_payload(data, redact_pii=_should_redact_pii())

    # ═══════════════════════════════════════════════════════════════════════
    # 4. garmin_data – consolidated detailed health data
    # ═══════════════════════════════════════════════════════════════════════

    @server.tool()
    async def garmin_data(
        data_type: str,
        day: str | None = None,
        end_date: str | None = None,
        days: int = 7,
    ) -> str:
        """
        Fetch detailed health data from Garmin Connect.

        data_type: "sleep", "hrv", "weight", "body_battery_events", or "body_battery_stress".
        day: YYYY-MM-DD for single-day data. If omitted, fetches a list.
        end_date: YYYY-MM-DD end of range for list mode (defaults to today).
        days: number of days for list mode (1..30, default 7).
        """
        try:
            dt = data_type.lower().strip()
            valid_types = ("sleep", "hrv", "weight", "body_battery_events", "body_battery_stress")
            if dt not in valid_types:
                raise InputValidationError(
                    f"Unknown data_type '{data_type}'. Valid: {', '.join(valid_types)}"
                )
            parsed_day = _parse_iso_date(day, field="day")
            parsed_end = _parse_iso_date(end_date, field="end_date")
            validated_days = _validate_int_range(
                days, field="days", minimum=1, maximum=MAX_DATA_DAYS
            )
        except InputValidationError as exc:
            return _error_json("invalid_input", str(exc))

        if dt == "body_battery_events":
            target_iso = (parsed_day or date.today()).isoformat()

            def _fetch_bb_events(client: Any) -> Any:
                return client.connectapi(
                    f"/wellness-service/wellness/bodyBattery/events/{target_iso}"
                )

            try:
                raw = await anyio.to_thread.run_sync(manager.run_with_client, _fetch_bb_events)
            except GarminAuthError as exc:
                return _safe_error("auth_error", "Garmin authentication failed", exc)
            except Exception as exc:
                return _safe_error(
                    "upstream_error", "Failed to fetch Body Battery events", exc
                )
            if not raw:
                return json.dumps({"message": "No Body Battery events for this day"})
            return serialize_payload(raw, redact_pii=_should_redact_pii())

        if dt == "body_battery_stress":
            target_iso = (parsed_day or date.today()).isoformat()

            def _fetch_bb_stress(client: Any) -> Any:
                from garth import DailyBodyBatteryStress

                return DailyBodyBatteryStress.get(target_iso, client=client)

            try:
                data = await anyio.to_thread.run_sync(manager.run_with_client, _fetch_bb_stress)
            except GarminAuthError as exc:
                return _safe_error("auth_error", "Garmin authentication failed", exc)
            except Exception as exc:
                return _safe_error(
                    "upstream_error", "Failed to fetch Body Battery/stress data", exc
                )
            if data is None:
                return json.dumps({"message": "No Body Battery/stress data for this day"})
            return serialize_payload(data, redact_pii=_should_redact_pii())

        cls_name = _DATA_CLASS_MAP[dt]
        day_iso = parsed_day.isoformat() if parsed_day else None
        end_iso = parsed_end.isoformat() if parsed_end else None

        def _fetch_data(client: Any) -> Any:
            import garth as _g

            cls = getattr(_g, cls_name)
            if day_iso:
                return cls.get(day_iso, client=client)
            return cls.list(end=end_iso, days=validated_days, client=client)

        try:
            data = await anyio.to_thread.run_sync(manager.run_with_client, _fetch_data)
        except GarminAuthError as exc:
            return _safe_error("auth_error", "Garmin authentication failed", exc)
        except Exception as exc:
            return _safe_error("upstream_error", f"Failed to fetch Garmin {dt} data", exc)

        if day_iso and data is None:
            return json.dumps({"message": f"No {dt} data for {day_iso}"})
        return serialize_payload(data, redact_pii=_should_redact_pii())

    # ═══════════════════════════════════════════════════════════════════════
    # 5. Activities
    # ═══════════════════════════════════════════════════════════════════════

    @server.tool()
    async def garmin_activities(start: int = 0, limit: int = 20) -> str:
        """
        List activities from Garmin Connect.
        start: pagination offset (0..10000), limit: max items (1..100, default 20).
        """
        try:
            validated_start = _validate_int_range(
                start, field="start", minimum=0, maximum=MAX_ACTIVITY_START
            )
            validated_limit = _validate_int_range(
                limit, field="limit", minimum=1, maximum=MAX_ACTIVITY_LIMIT
            )
        except InputValidationError as exc:
            return _error_json("invalid_input", str(exc))

        def _fetch(client: Any) -> Any:
            return client.connectapi(
                "/activitylist-service/activities/search/activities",
                params={"start": str(validated_start), "limit": str(validated_limit)},
            )

        try:
            result = await anyio.to_thread.run_sync(manager.run_with_client, _fetch)
        except GarminAuthError as exc:
            return _safe_error("auth_error", "Garmin authentication failed", exc)
        except Exception as exc:
            return _safe_error("upstream_error", "Failed to fetch Garmin activities", exc)

        if result is None:
            return json.dumps([])
        if isinstance(result, list):
            activities = result
        elif isinstance(result, dict) and "activities" in result:
            activities = result["activities"]
        else:
            activities = [result]
        return serialize_payload(activities, redact_pii=_should_redact_pii())

    @server.tool()
    async def garmin_activity_details(activity_id: int) -> str:
        """
        Get full details for one activity by numeric ID (running, cycling, strength, etc.).
        Use garmin_activities first to get valid positive integer activity_id values.
        """
        try:
            validated_id = _validate_int_range(
                activity_id, field="activity_id", minimum=1, maximum=MAX_ACTIVITY_ID
            )
        except InputValidationError as exc:
            return _error_json("invalid_input", str(exc))

        def _fetch(client: Any) -> Any:
            return client.connectapi(f"/activity-service/activity/{validated_id}")

        try:
            result = await anyio.to_thread.run_sync(manager.run_with_client, _fetch)
        except GarminAuthError as exc:
            return _safe_error("auth_error", "Garmin authentication failed", exc)
        except Exception as exc:
            return _safe_error("upstream_error", "Failed to fetch activity details", exc)

        if result is None:
            return json.dumps({"message": "No activity found for this ID"})
        return serialize_payload(result, redact_pii=_should_redact_pii())

    @server.tool()
    async def garmin_activity_types() -> str:
        """List all Garmin activity types (running, cycling, strength_training, etc.)."""
        def _fetch(client: Any) -> Any:
            return client.connectapi("/activity-service/activity/activityTypes")

        try:
            result = await anyio.to_thread.run_sync(manager.run_with_client, _fetch)
        except GarminAuthError as exc:
            return _safe_error("auth_error", "Garmin authentication failed", exc)
        except Exception as exc:
            return _safe_error("upstream_error", "Failed to fetch activity types", exc)

        if result is None:
            return json.dumps([])
        return serialize_payload(result, redact_pii=_should_redact_pii())

    # ═══════════════════════════════════════════════════════════════════════
    # 6. Biomarkers & daily summary
    # ═══════════════════════════════════════════════════════════════════════

    @server.tool()
    async def garmin_daily_summary(day: str) -> str:
        """
        Get one-day wellness summary (biomarkers): RHR, min/max HR, stress, steps, distance,
        calories, SpO2, respiration, body battery, intensity minutes, floors, sleep summary.
        day: YYYY-MM-DD.
        """
        try:
            parsed_day = _parse_iso_date(day, field="day", required=True)
        except InputValidationError as exc:
            return _error_json("invalid_input", str(exc))

        assert parsed_day is not None
        day_iso = parsed_day.isoformat()

        def _fetch(client: Any) -> Any:
            encoded_display = manager.get_encoded_display_name(client)
            return client.connectapi(
                f"/usersummary-service/usersummary/daily/{encoded_display}",
                params={"calendarDate": day_iso},
            )

        try:
            result = await anyio.to_thread.run_sync(manager.run_with_client, _fetch)
        except GarminAuthError as exc:
            return _safe_error("auth_error", "Garmin authentication failed", exc)
        except Exception as exc:
            return _safe_error("upstream_error", "Failed to fetch daily summary", exc)

        if result is None:
            return json.dumps({"message": "No summary for this day"})
        return serialize_payload(result, redact_pii=_should_redact_pii())

    @server.tool()
    async def garmin_resting_heart_rate(end_date: str | None = None, days: int = 7) -> str:
        """
        Get resting heart rate (RHR) for one or more days.
        end_date: YYYY-MM-DD or omit for today. days: 1..90 (default 7).
        """
        try:
            parsed_end = _parse_iso_date(end_date, field="end_date")
            validated_days = _validate_int_range(
                days, field="days", minimum=1, maximum=MAX_RHR_DAYS
            )
        except InputValidationError as exc:
            return _error_json("invalid_input", str(exc))

        end = parsed_end or date.today()
        start = end - timedelta(days=validated_days - 1)

        def _fetch(client: Any) -> Any:
            encoded_display = manager.get_encoded_display_name(client)
            return client.connectapi(
                f"/userstats-service/wellness/daily/{encoded_display}",
                params={
                    "fromDate": start.isoformat(),
                    "untilDate": end.isoformat(),
                    "metricId": "60",
                },
            )

        try:
            result = await anyio.to_thread.run_sync(manager.run_with_client, _fetch)
        except GarminAuthError as exc:
            return _safe_error("auth_error", "Garmin authentication failed", exc)
        except Exception as exc:
            return _safe_error("upstream_error", "Failed to fetch resting heart rate", exc)

        if result is None:
            return json.dumps({"message": "No RHR data for this range"})
        return serialize_payload(result, redact_pii=_should_redact_pii())

    # ═══════════════════════════════════════════════════════════════════════
    # 7. Aggregate summary report
    # ═══════════════════════════════════════════════════════════════════════

    @server.tool()
    async def garmin_summary_report(
        period: str = "weekly",
        end_date: str | None = None,
    ) -> str:
        """
        Generate a comprehensive summary of all essential biomarkers and activity stats.

        period: "daily" (1 day), "weekly" (7 days), "biweekly" (14 days), or "monthly" (30 days).
        end_date: YYYY-MM-DD (defaults to today).
        """
        try:
            period_key = period.lower().strip()
            if period_key not in _SUMMARY_PERIOD_DAYS:
                valid = ", ".join(_SUMMARY_PERIOD_DAYS)
                raise InputValidationError(
                    f"Unknown period '{period}'. Valid: {valid}"
                )
            parsed_end = _parse_iso_date(end_date, field="end_date")
        except InputValidationError as exc:
            return _error_json("invalid_input", str(exc))

        end = parsed_end or date.today()
        num_days = _SUMMARY_PERIOD_DAYS[period_key]
        start = end - timedelta(days=num_days - 1)

        def _fetch(client: Any) -> dict[str, Any]:
            summary = _collect_period_summary(manager, client, start, end)
            summary["report_type"] = period_key
            return summary

        try:
            summary = await anyio.to_thread.run_sync(manager.run_with_client, _fetch)
        except GarminAuthError as exc:
            return _safe_error("auth_error", "Garmin authentication failed", exc)
        except Exception as exc:
            return _safe_error("upstream_error", "Failed to generate summary report", exc)

        return serialize_payload(summary, redact_pii=_should_redact_pii())

    return server


# Default local stdio server instance and session manager
_default_session_manager = GarminSessionManager(remote=False)
mcp = create_server(remote=False, session_manager=_default_session_manager)


def create_http_app(
    *,
    auth: TokenVerifier | None = None,
    env: Mapping[str, str] | None = None,
    session_manager: GarminSessionManager | None = None,
) -> Any:
    """
    Create a hardened, fail-closed stateless Streamable HTTP ASGI app ready for
    Cloudflare Containers or any TLS-terminating cloud runtime.
    """
    source = os.environ if env is None else env
    resolved_auth = auth if auth is not None else build_auth_provider_from_env(source)
    mcp_path = (source.get("MCP_HTTP_PATH") or "/mcp").strip()
    if not mcp_path.startswith("/"):
        mcp_path = "/" + mcp_path

    manager = session_manager or GarminSessionManager(remote=True)
    server = create_server(auth=resolved_auth, remote=True, session_manager=manager)
    app = server.http_app(
        path=mcp_path,
        stateless_http=True,
        transport="streamable-http",
    )
    return apply_http_security_middleware(app, env=source)


# ═══════════════════════════════════════════════════════════════════════════
# Entrypoint
# ═══════════════════════════════════════════════════════════════════════════

def run() -> None:
    transport = (os.environ.get("MCP_TRANSPORT") or "stdio").strip().lower()
    if transport == "stdio":
        mcp.run(transport="stdio")
        return

    if transport in {"http", "streamable-http"}:
        import uvicorn

        host = (os.environ.get("HOST") or "0.0.0.0").strip()
        port = int(os.environ.get("PORT") or "8080")
        app = create_http_app()
        uvicorn.run(
            app,
            host=host,
            port=port,
            access_log=False,
            server_header=False,
            date_header=False,
        )
        return

    raise ValueError(
        f"Unsupported MCP_TRANSPORT '{transport}'. Expected 'stdio' or 'streamable-http'."
    )


if __name__ == "__main__":
    run()
