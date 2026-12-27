"""intervals.icu client: one bulk update of wellness records, plus a read-only access check.

PUT /api/v1/athlete/{id}/wellness-bulk with HTTP Basic auth: user "API_KEY",
password = the personal API key (Settings > Developer Settings on intervals.icu).
Limits: 5,000 requests per day and 2,500 per 15 minutes. A normal sync sends
one request; a one-year backfill about four.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import date

import httpx

from ghti.errors import IntervalsError
from ghti.wait import retry_wait, too_long

BASE_URL = "https://intervals.icu/api/v1"
CHUNK_SIZE = 100  # days per request
MAX_REQUESTS_PER_RUN = 100  # far below the daily limit, even with 4 runs a day

# `icu_permission` of the athlete object: what this key may do with that athlete.
# Enum of the intervals.icu OpenAPI v1.0.0 (read 6 November 2026); the document
# gives the three values and no description, so anything else is read as unknown.
PERMISSIONS = ("NONE", "READ", "WRITE")


class IntervalsClient:
    def __init__(
        self,
        http: httpx.Client,
        api_key: str,
        athlete_id: str,
        max_retries: int = 3,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.http = http
        self.auth = httpx.BasicAuth("API_KEY", api_key)
        self.athlete_id = athlete_id
        self.max_retries = max_retries
        self.sleep = sleep
        self.requests = 0

    def check_access(self, day: date) -> None:
        """One read-only request: does this key open this athlete's wellness page?

        Used by `ghti check` before the first sync. It asks for a single day and
        looks only at the status code: no value is kept, printed or written.
        """
        url = f"{BASE_URL}/athlete/{self.athlete_id}/wellness"
        self.requests += 1
        params = {"oldest": day.isoformat(), "newest": day.isoformat()}
        response = self.http.get(url, params=params, auth=self.auth)
        if response.status_code >= 400:
            raise _error(response, self.athlete_id)

    def write_permission(self) -> str | None:
        """What this key may do with this athlete: "WRITE", "READ", "NONE" or
        None when intervals.icu does not say.

        One read-only request to `GET /athlete/{id}`, whose answer carries
        `icu_permission`. A key that opens the wellness page can still be
        read-only: `ghti check` would pass and the first PUT of the first sync
        would fail. Nothing here raises: a missing field, an unexpected value or
        a failed request means "not verified", and the caller says so instead of
        turning a silence into a problem.
        """
        url = f"{BASE_URL}/athlete/{self.athlete_id}"
        self.requests += 1
        try:
            response = self.http.get(url, auth=self.auth)
            if response.status_code >= 400:
                return None
            athlete = response.json()
        except (httpx.HTTPError, ValueError):
            return None
        if not isinstance(athlete, dict):
            return None
        permission = athlete.get("icu_permission")
        return permission if permission in PERMISSIONS else None

    def read_back(self, oldest: date, newest: date, fields: set[str]) -> dict[str, dict]:
        """Read the days just sent, to tell "sent" from "saved".

        One request for a whole window, asking only for the fields that were
        sent (`fields` also drops null values from the answer, so a field that
        is absent here was not kept). The bulk PUT answers 200 with no body
        (intervals.icu OpenAPI, read 6 November 2026), so this is the only
        proof a day is really on intervals.icu.
        """
        url = f"{BASE_URL}/athlete/{self.athlete_id}/wellness"
        params = {
            "oldest": oldest.isoformat(),
            "newest": newest.isoformat(),
            "fields": ",".join(sorted(fields | {"id"})),
        }
        self.requests += 1
        response = self.http.get(url, params=params, auth=self.auth)
        if response.status_code >= 400:
            raise _error(response, self.athlete_id)
        try:
            records = response.json()
        except ValueError as error:
            raise IntervalsError(f"intervals.icu answered something that is not JSON: {response.text[:200]}") from error
        if not isinstance(records, list):
            raise IntervalsError(f"intervals.icu answered {type(records).__name__}, expected a list of days.")
        return {
            str(record["id"]): record
            for record in records
            if isinstance(record, dict) and record.get("id") is not None
        }

    def put_wellness(self, records: list[dict]) -> None:
        """Send records (each with "id" = ISO date), CHUNK_SIZE at a time."""
        url = f"{BASE_URL}/athlete/{self.athlete_id}/wellness-bulk"
        for i in range(0, len(records), CHUNK_SIZE):
            self._request("PUT", url, json=records[i : i + CHUNK_SIZE])

    def upload_activity(
        self,
        filename: str,
        content: bytes,
        *,
        name: str,
        description: str = "",
        external_id: str = "",
    ) -> dict:
        """Upload a TCX/FIT activity file to intervals.icu (idempotent via external_id)."""
        url = f"{BASE_URL}/athlete/{self.athlete_id}/activities"
        params: dict[str, str] = {"name": name}
        if description:
            params["description"] = description
        if external_id:
            params["external_id"] = external_id
        files = {"file": (filename, content, "application/vnd.garmin.tcx+xml")}
        response = self._request("POST", url, params=params, files=files)
        if not response.content:
            return {}
        try:
            data = response.json()
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}

    def update_activity(self, activity_id: str, payload: dict) -> dict:
        """Update fields on an uploaded activity (e.g. set `type` to `RockClimbing`)."""
        url = f"{BASE_URL}/activity/{activity_id}"
        response = self._request("PUT", url, json=payload)
        if not response.content:
            return {}
        try:
            data = response.json()
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}

    def _request(self, method: str, url: str, **kwargs) -> httpx.Response:
        for attempt in range(self.max_retries + 1):
            if self.requests >= MAX_REQUESTS_PER_RUN:
                raise IntervalsError("Too many intervals.icu requests in one run; stopping to respect the limits.")
            self.requests += 1
            response = self.http.request(method, url, auth=self.auth, **kwargs)
            if response.status_code < 400:
                return response
            if response.status_code in (429, 502, 503, 504) and attempt < self.max_retries:
                header = response.headers.get("Retry-After")
                wait = retry_wait(header, 30 * (attempt + 1))
                if wait is None:  # a long pause asked by the server: stop instead of blocking
                    raise _error(response, self.athlete_id, too_long(header))
                self.sleep(wait)
                continue
            raise _error(response, self.athlete_id)
        raise AssertionError("unreachable")


def _error(response: httpx.Response, athlete_id: str, extra: str = "") -> IntervalsError:
    code = response.status_code
    if code in (401, 403):
        return IntervalsError(
            f"intervals.icu refused the request (HTTP {code}). Check INTERVALS_API_KEY "
            f"and INTERVALS_ATHLETE_ID (now {athlete_id!r}; '0' means the key's owner)."
        )
    if code == 404:
        return IntervalsError(f"intervals.icu athlete {athlete_id!r} not found (HTTP 404). Check INTERVALS_ATHLETE_ID.")
    if code == 429:
        return IntervalsError("intervals.icu rate limit reached (HTTP 429). The next run will try again." + extra)
    return IntervalsError(f"intervals.icu error HTTP {code}: {response.text[:200]}" + extra)
