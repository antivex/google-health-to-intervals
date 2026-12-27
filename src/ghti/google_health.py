"""Small client for the Google Health API v4 (read only).

Endpoints (https://developers.google.com/health/reference/rest/v4/users.dataTypes.dataPoints):
- GET  /v4/users/me/dataTypes/{type}/dataPoints             (list)
- GET  /v4/users/me/dataTypes/{type}/dataPoints:reconcile   (reconcile)
- POST /v4/users/me/dataTypes/{type}/dataPoints:dailyRollUp (daily totals)
The rate limit is 300 requests per minute per user; a sync uses about ten.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta

import httpx

from ghti.errors import GoogleHealthError
from ghti.mapping import Metric, build_filter, other_spelling
from ghti.wait import retry_wait, too_long

BASE_URL = "https://health.googleapis.com/v4/users/me/dataTypes"
RETRY_STATUSES = {429, 500, 502, 503, 504}
MAX_ROLLUP_DAYS = 90  # documented maximum range of dailyRollUp for steps
MAX_PAGES = 200  # safety net against a pagination loop


class GoogleHealthClient:
    def __init__(
        self,
        http: httpx.Client,
        access_token: str,
        max_retries: int = 3,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.http = http
        self.headers = {"Authorization": f"Bearer {access_token}"}
        self.max_retries = max_retries
        self.sleep = sleep
        self.requests = 0
        # Set once, when a 400 shows the other spelling of the filter path is
        # the right one (see mapping.other_spelling). From then on every metric
        # uses it, because the spelling is a rule of the API, not of one metric.
        self.filter_respelled = False
        self.notes: list[str] = []

    def _call(self, method: str, url: str, **kwargs) -> dict:
        for attempt in range(self.max_retries + 1):
            self.requests += 1
            response = self.http.request(method, url, headers=self.headers, **kwargs)
            if response.status_code < 400:
                return response.json() if response.content else {}
            if response.status_code in RETRY_STATUSES and attempt < self.max_retries:
                header = response.headers.get("Retry-After")
                wait = retry_wait(header, 2**attempt * 5)
                if wait is None:  # Google asked for a long pause: stop, do not block for an hour
                    raise _error(response, too_long(header))
                self.sleep(wait)
                continue
            raise _error(response)
        raise AssertionError("unreachable")

    def fetch(self, metric: Metric, start: date, end: date) -> list[dict]:
        """All data points of `metric` for the days start..end (inclusive)."""
        if metric.method == "dailyRollUp":
            return self._daily_rollup(metric, start, end)
        field = self._filter_field(metric)
        try:
            return self._list(metric, field, start, end)
        except GoogleHealthError as error:
            other = other_spelling(field)
            if other is None or self.filter_respelled or not _looks_like_filter_error(error):
                raise
            points = self._list(metric, other, start, end)  # if this fails too, its own error is the one shown
            self.filter_respelled = True
            self.notes.append(
                f'Google wanted the day filter written "{other}", not "{field}": '
                "used for the rest of this run, one extra request. Nothing for you to do."
            )
            return points

    def _filter_field(self, metric: Metric) -> str:
        field = metric.filter_field or ""  # None only for dailyRollUp, which does not come here
        return (other_spelling(field) or field) if self.filter_respelled else field

    def fetch_exercises(self, start: date, end: date) -> list[dict]:
        """All `exercise` session data points whose civil start date is in start..end (inclusive)."""
        field = "exercise.interval.civil_start_time"
        if self.filter_respelled:
            field = other_spelling(field) or field
        try:
            return self._list_raw("exercise", build_filter(field, start, end + timedelta(days=1)), page_size=25)
        except GoogleHealthError as error:
            other = other_spelling(field)
            if other is None or self.filter_respelled or not _looks_like_filter_error(error):
                raise
            points = self._list_raw("exercise", build_filter(other, start, end + timedelta(days=1)), page_size=25)
            self.filter_respelled = True
            self.notes.append(
                f'Google wanted the day filter written "{other}", not "{field}": '
                "used for the rest of this run, one extra request. Nothing for you to do."
            )
            return points

    def fetch_heart_rate(self, start_time: datetime, end_time: datetime) -> list[dict]:
        """All `heart-rate` sample data points in [start_time, end_time] (UTC)."""
        start_iso = start_time.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        # Exclusive upper bound in AIP-160; add 1s so a sample at exact end_time is included.
        end_iso = (end_time.astimezone(UTC) + timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        field = "heart_rate.sample_time.physical_time"
        if self.filter_respelled:
            field = other_spelling(field) or field
        expr = f'{field} >= "{start_iso}" AND {field} < "{end_iso}"'
        try:
            return self._list_raw("heart-rate", expr, page_size=1000)
        except GoogleHealthError as error:
            other = other_spelling(field)
            if other is None or self.filter_respelled or not _looks_like_filter_error(error):
                raise
            other_expr = f'{other} >= "{start_iso}" AND {other} < "{end_iso}"'
            points = self._list_raw("heart-rate", other_expr, page_size=1000)
            self.filter_respelled = True
            return points

    def _list_raw(self, data_type: str, filter_expr: str, page_size: int, suffix: str = "") -> list[dict]:
        url = f"{BASE_URL}/{data_type}/dataPoints{suffix}"
        params: dict[str, str | int] = {"filter": filter_expr, "pageSize": page_size}
        points: list[dict] = []
        for _ in range(MAX_PAGES):
            data = self._call("GET", url, params=params)
            points.extend(data.get("dataPoints", []))
            token = data.get("nextPageToken")
            if not token:
                break
            params["pageToken"] = token
        return points

    def _list(self, metric: Metric, field: str, start: date, end: date) -> list[dict]:
        suffix = ":reconcile" if metric.method == "reconcile" else ""
        return self._list_raw(
            metric.data_type,
            build_filter(field, start, end + timedelta(days=1)),
            page_size=metric.page_size,
            suffix=suffix,
        )

    def _daily_rollup(self, metric: Metric, start: date, end: date) -> list[dict]:
        url = f"{BASE_URL}/{metric.data_type}/dataPoints:dailyRollUp"
        points: list[dict] = []
        chunk_start = start
        while chunk_start <= end:
            chunk_end = min(end, chunk_start + timedelta(days=MAX_ROLLUP_DAYS - 1))
            body: dict = {
                "range": {"start": _civil(chunk_start), "end": _civil(chunk_end + timedelta(days=1))},
                "windowSizeDays": 1,
                "pageSize": metric.page_size,
            }
            for _ in range(MAX_PAGES):
                data = self._call("POST", url, json=body)
                points.extend(data.get("rollupDataPoints", []))
                token = data.get("nextPageToken")
                if not token:
                    break
                body["pageToken"] = token
            chunk_start = chunk_end + timedelta(days=1)
        return points


def _civil(day: date) -> dict:
    """CivilDateTime at local midnight."""
    return {
        "date": {"year": day.year, "month": day.month, "day": day.day},
        "time": {"hours": 0, "minutes": 0, "seconds": 0, "nanos": 0},
    }


def _looks_like_filter_error(error: GoogleHealthError) -> bool:
    """True when a 400 blames the filter, so retrying with the other spelling
    of the field path can help. Any other 400 (a real bug in our request) is left
    alone, so a wrong guess is never hidden behind a second request."""
    if error.status != 400:
        return False
    message = str(error).lower()
    return "filter" in message or "invalid_argument" in message or "field" in message


def _error(response: httpx.Response, extra: str = "") -> GoogleHealthError:
    """Turn a Google error into a message that says what to do."""
    try:
        error = response.json().get("error", {})
        message = str(error.get("message", "")) or response.reason_phrase
        status = str(error.get("status", ""))
    except (ValueError, AttributeError):
        message, status = response.text[:200], ""
    code = response.status_code
    hint = ""
    if code == 403 and ("disabled" in message.lower() or "has not been used" in message.lower()):
        hint = " Enable the Google Health API in your Google Cloud project."
    elif code == 403:
        hint = " The permission for this data was not granted: authorize again and tick every box."
    elif code == 401:
        hint = " The access token was refused: authorize again."
    elif code == 429:
        hint = " Google rate limit reached: try again later."
    return GoogleHealthError(f"Google Health API error {code} {status}: {message}.{hint}{extra}".strip(), code)
