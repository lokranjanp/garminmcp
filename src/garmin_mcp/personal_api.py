"""Read-only transport for Garmin Connect's documented Personal API."""

from __future__ import annotations

import re
from datetime import date, timedelta
from typing import Any

import httpx

BASE_URL = "https://personal.connectapi.garmin.com"
TOKEN_PATH = "/personalapitoken-service/personal-api/personal-api-key/token"
PROFILE_PATH = "/userprofile-service/userprofile/settings"
DAILY_SUMMARY_PATH = "/usersummary-service/usersummary/daily"
_TOKEN_FORMAT = re.compile(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")


class GarminAuthError(RuntimeError):
    """Garmin rejected the Personal API key or its bearer token."""


class PersonalApiClient:
    def __init__(self, api_key: str, *, timeout: float, transport=None):
        self._api_key = api_key
        self._bearer = ""
        self._http = httpx.Client(base_url=BASE_URL, timeout=timeout, transport=transport)

    def close(self) -> None:
        self._http.close()

    def _obtain_token(self) -> None:
        response = self._http.post(TOKEN_PATH, headers={"Authorization": f"ApiKey {self._api_key}"})
        if response.status_code in (400, 401, 403):
            raise GarminAuthError("Garmin rejected the Personal API key.")
        response.raise_for_status()
        token = response.text.strip()
        if not _TOKEN_FORMAT.fullmatch(token):
            raise GarminAuthError("Garmin did not return a Personal API bearer token.")
        self._bearer = token

    def connectapi(self, path: str, *, params=None) -> Any:
        if not path.startswith("/") or path.startswith("//"):
            raise ValueError("Use a relative Garmin Personal API path.")
        if not self._bearer:
            self._obtain_token()

        def fetch():
            return self._http.get(
                path,
                params=params,
                headers={"Accept": "application/json", "Authorization": f"Bearer {self._bearer}"},
            )

        response = fetch()
        if response.status_code == 401:
            self._obtain_token()
            response = fetch()
        if response.status_code in (401, 403):
            raise GarminAuthError("Garmin denied access to the requested Personal API resource.")
        response.raise_for_status()
        return None if response.status_code == 204 else response.json()


def daily_summary(client: PersonalApiClient, day: date) -> Any:
    return client.connectapi(DAILY_SUMMARY_PATH, params={"calendarDate": day.isoformat()})


def summaries(client: PersonalApiClient, start: date, end: date) -> list[dict]:
    rows = []
    while start <= end:
        until = min(end, start + timedelta(days=27))
        result = client.connectapi(
            "/usersummary-service/v2/dailysummaries",
            params={"startDate": start.isoformat(), "endDate": until.isoformat()},
        )
        rows.extend((result or {}).get("data") or [])
        start = until + timedelta(days=1)
    return rows
