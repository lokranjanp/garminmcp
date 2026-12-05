"""Adapt Personal API responses to the MCP health tools' existing shapes."""

from __future__ import annotations

import re
from datetime import date, timedelta
from typing import Any

from .personal_api import PersonalApiClient, daily_summary, summaries

METRIC_PERIODS = {
    "steps": ("daily", "weekly"),
    "sleep": ("daily",),
    "stress": ("daily", "weekly"),
    "hydration": ("daily",),
    "intensity_minutes": ("daily", "weekly"),
    "hrv": ("daily",),
}
_SUMMARY_STATS = {
    "steps": "steps",
    "stress": "stress",
    "hydration": "hydration",
}
_KEY_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")


def snake_keys(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            _KEY_BOUNDARY.sub("_", key).lower(): snake_keys(item) for key, item in value.items()
        }
    if isinstance(value, list):
        return [snake_keys(item) for item in value]
    return value


def _date_params(start: date, end: date) -> dict[str, str]:
    return {"startDate": start.isoformat(), "endDate": end.isoformat()}


def _daily_metrics(client: PersonalApiClient, metric: str, start: date, end: date) -> list[dict]:
    if metric == "intensity_minutes":
        return [
            {
                "calendar_date": row["calendarDate"],
                "weekly_goal": row["intensityMinutes"].get("goal"),
                "moderate_value": row["intensityMinutes"].get("moderate"),
                "vigorous_value": row["intensityMinutes"].get("vigorous"),
            }
            for row in summaries(client, start, end)
            if row.get("calendarDate") and row.get("intensityMinutes")
        ]

    rows = []
    while start <= end:
        until = min(end, start + timedelta(days=27))
        if metric == "sleep":
            sleep = client.connectapi(
                "/sleep-service/sleep/dailySleepSummariesByDate",
                params=_date_params(start, until),
            )
            rows.extend(
                {
                    "calendarDate": item["calendarDate"],
                    "value": ((item.get("sleepScores") or {}).get("overall") or {}).get("value"),
                }
                for item in sleep or []
                if item.get("calendarDate")
            )
        elif metric == "hrv":
            response = client.connectapi(f"/hrv-service/hrv/daily/{start}/{until}")
            rows.extend((response or {}).get("hrvSummaries") or [])
        else:
            path = f"/usersummary-service/stats/{_SUMMARY_STATS[metric]}/daily/{start}/{until}"
            response = client.connectapi(path)
            for item in response or []:
                values = item.get("values")
                rows.append(
                    {**{k: v for k, v in item.items() if k != "values"}, **values}
                    if isinstance(values, dict)
                    else item
                )
        start = until + timedelta(days=1)
    return snake_keys(rows)


def metric_series(
    client: PersonalApiClient, metric: str, period: str, end: date, count: int
) -> list[dict]:
    if period == "daily":
        return _daily_metrics(client, metric, end - timedelta(days=count - 1), end)

    # The Personal API publishes daily values. Fold whole calendar weeks for callers of
    # the weekly tool, with the current week ending on the requested date.
    week_start = end - timedelta(days=end.weekday())
    start = week_start - timedelta(weeks=count - 1)
    weeks: dict[str, list[dict]] = {}
    for row in _daily_metrics(client, metric, start, end):
        if not row.get("calendar_date"):
            continue
        day = date.fromisoformat(row["calendar_date"])
        monday = day - timedelta(days=day.weekday())
        weeks.setdefault(monday.isoformat(), []).append(row)

    result = []
    for week, days in sorted(weeks.items()):
        if metric == "steps":
            steps = sum(day.get("total_steps") or 0 for day in days)
            distance = sum(day.get("total_distance") or 0 for day in days)
            values = {
                "total_steps": steps,
                "total_distance": distance,
                "average_steps": steps / len(days),
                "average_distance": distance / len(days),
                "wellness_data_days_count": len(days),
            }
        elif metric == "stress":
            scores = [
                day["overall_stress_level"]
                for day in days
                if day.get("overall_stress_level") is not None
            ]
            if not scores:
                continue
            values = {"value": round(sum(scores) / len(scores))}
        else:
            values = {
                "weekly_goal": days[-1]["weekly_goal"],
                "moderate_value": sum(day["moderate_value"] or 0 for day in days),
                "vigorous_value": sum(day["vigorous_value"] or 0 for day in days),
            }
        result.append({"calendar_date": week, **values})
    return result


def health_data(
    client: PersonalApiClient, kind: str, day: date | None, end: date, days: int
) -> Any:
    start = day or end - timedelta(days=days - 1)
    if kind == "weight":
        end = day or end
        response = client.connectapi(f"/weight-service/weight/all/{start}/{end}")
        weights = sorted(snake_keys(response or []), key=lambda row: row.get("timestamp_gmt") or 0)
        return (weights[-1] if weights else None) if day else weights
    if kind == "sleep":
        if day:
            sleep = client.connectapi(
                "/sleep-service/sleep/dailySleep", params={"date": day.isoformat()}
            )
            return {"daily_sleep_dto": snake_keys(sleep)} if sleep and sleep.get("id") else None
        sleep = client.connectapi(
            "/sleep-service/sleep/dailySleepSummariesByDate", params=_date_params(start, end)
        )
        return [{"daily_sleep_dto": snake_keys(row)} for row in sleep or [] if row.get("id")]
    if kind == "hrv":
        if day:
            return snake_keys(client.connectapi(f"/hrv-service/hrv/{day}"))
        rows = [
            client.connectapi(f"/hrv-service/hrv/{start + timedelta(days=i)}") for i in range(days)
        ]
        return snake_keys([row for row in rows if row])

    day = day or date.today()
    if kind == "body_battery_events":
        return (daily_summary(client, day) or {}).get("bodyBatteryActivityEventList") or []
    battery = client.connectapi(
        "/wellness-service/wellness/bodyBattery/reports/daily", params=_date_params(day, day)
    )
    stress = _daily_metrics(client, "stress", day, day)
    return {
        "calendar_date": day.isoformat(),
        "body_battery": snake_keys(battery or []),
        "stress": stress,
    }
