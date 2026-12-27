"""Tests for Google Health exercise -> TCX -> intervals.icu sync."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from datetime import UTC, date, datetime, timedelta

import httpx
import respx

from ghti.activities import (
    CLIMBING_TYPES,
    TCX_NS,
    build_tcx,
    matches_filter,
    parse_activity_types,
    parse_exercise,
    parse_heart_rate,
)
from ghti.config import Settings
from ghti.crypto import Keys
from ghti.google_health import BASE_URL as GH_BASE
from ghti.intervals import BASE_URL as ICU_BASE
from ghti.oauth import SCOPES, StoredToken, TOKEN_ENDPOINT, TokenStore
from ghti.sync import run_sync


def _exercise_point(
    *,
    point_id: str = "ex-1",
    exercise_type: str = "ROCK_CLIMBING",
    display_name: str = "Bouldering Session",
    start_iso: str = "2026-12-26T17:00:00Z",
    end_iso: str = "2026-12-26T18:30:00Z",
    civil_date: tuple[int, int, int] = (2026, 12, 26),
    calories: float = 520.0,
    avg_hr: str = "134",
    notes: str = "Merged climbing session",
) -> dict:
    y, m, d = civil_date
    return {
        "name": f"users/me/dataTypes/exercise/dataPoints/{point_id}",
        "exercise": {
            "exerciseType": exercise_type,
            "displayName": display_name,
            "activeDuration": "5400s",
            "notes": notes,
            "interval": {
                "startTime": start_iso,
                "endTime": end_iso,
                "civilStartTime": {"date": {"year": y, "month": m, "day": d}},
                "civilEndTime": {"date": {"year": y, "month": m, "day": d}},
            },
            "metricsSummary": {
                "caloriesKcal": calories,
                "averageHeartRateBeatsPerMinute": avg_hr,
            },
        },
    }


def _hr_point(ts_iso: str, bpm: str | int) -> dict:
    return {
        "heartRate": {
            "beatsPerMinute": bpm,
            "sampleTime": {"physicalTime": ts_iso},
        }
    }


def test_parse_exercise_and_filter():
    point = _exercise_point()
    ex = parse_exercise(point)
    assert ex is not None
    assert ex.external_id == "gh-exercise-ex-1"
    assert ex.exercise_type == "ROCK_CLIMBING"
    assert ex.intervals_type == "RockClimbing"
    assert ex.tcx_sport == "Other"
    assert ex.display_name == "Bouldering Session"
    assert ex.active_seconds == 5400.0
    assert ex.calories_kcal == 520.0
    assert ex.average_hr == 134
    assert ex.civil_date == date(2026, 12, 26)
    assert ex.notes == "Merged climbing session"

    assert matches_filter(ex, CLIMBING_TYPES)
    assert matches_filter(ex, ("climbing",))
    assert matches_filter(ex, ("ALL",))
    assert not matches_filter(ex, ("running",))
    assert not matches_filter(ex, ())
    assert parse_activity_types("climbing") == CLIMBING_TYPES
    assert parse_activity_types("running, yoga") == ("RUNNING", "TREADMILL_RUNNING", "TRAIL_RUNNING", "YOGA")


def test_build_tcx_with_heart_rate_stream():
    ex = parse_exercise(_exercise_point())
    assert ex is not None
    samples = [
        parse_heart_rate(_hr_point("2026-12-26T17:05:00Z", "120")),
        parse_heart_rate(_hr_point("2026-12-26T17:30:00Z", 150)),
        parse_heart_rate(_hr_point("2026-12-26T18:10:00Z", "140")),
        # Outside window -> should be excluded
        parse_heart_rate(_hr_point("2026-12-26T19:00:00Z", "95")),
    ]
    valid_samples = [s for s in samples if s is not None]
    xml_bytes = build_tcx(ex, valid_samples)

    root = ET.fromstring(xml_bytes)
    ns = {"t": TCX_NS}
    activity = root.find("t:Activities/t:Activity", ns)
    assert activity is not None
    assert activity.attrib["Sport"] == "Other"
    lap = activity.find("t:Lap", ns)
    assert lap is not None
    assert lap.findtext("t:TotalTimeSeconds", namespaces=ns) == "5400.0"
    assert lap.findtext("t:Calories", namespaces=ns) == "520"
    assert lap.findtext("t:AverageHeartRateBpm/t:Value", namespaces=ns) == "137"
    assert lap.findtext("t:MaximumHeartRateBpm/t:Value", namespaces=ns) == "150"

    trackpoints = lap.findall("t:Track/t:Trackpoint", ns)
    assert len(trackpoints) == 3
    bpms = [tp.findtext("t:HeartRateBpm/t:Value", namespaces=ns) for tp in trackpoints]
    assert bpms == ["120", "150", "140"]
    assert activity.findtext("t:Notes", namespaces=ns) == "Merged climbing session"


def test_build_tcx_without_hr_stream_falls_back_to_endpoints():
    ex = parse_exercise(_exercise_point(avg_hr="128"))
    assert ex is not None
    xml_bytes = build_tcx(ex, [])
    root = ET.fromstring(xml_bytes)
    ns = {"t": TCX_NS}
    trackpoints = root.findall("t:Activities/t:Activity/t:Lap/t:Track/t:Trackpoint", ns)
    assert len(trackpoints) == 2
    assert trackpoints[0].findtext("t:Time", namespaces=ns) == "2026-12-26T17:00:00Z"
    assert trackpoints[1].findtext("t:Time", namespaces=ns) == "2026-12-26T18:30:00Z"
    assert trackpoints[0].findtext("t:HeartRateBpm/t:Value", namespaces=ns) == "128"


def _settings_with_token(tmp_path, activity_types=CLIMBING_TYPES, lag_days=1) -> Settings:
    token_file = tmp_path / "token.enc"
    settings = Settings(
        google_client_id="client-id",
        google_client_secret="client-secret-1234",
        intervals_api_key="intervals-key-5678",
        intervals_athlete_id="0",
        token_file=token_file,
        timezone="Europe/Prague",
        activity_types=activity_types,
        activities_lag_days=lag_days,
    )
    now = datetime(2026, 12, 27, 12, 0, tzinfo=UTC)
    token = StoredToken("refresh-tok", now, now + timedelta(days=6), list(SCOPES), expiry_known=True)
    TokenStore(token_file, Keys(settings.google_client_secret, settings.intervals_api_key)).save(token)
    return settings


def test_sync_uploads_only_climbing_with_lag_and_sets_rock_climbing_type(tmp_path):
    settings = _settings_with_token(tmp_path)
    yesterday_climb = _exercise_point(
        point_id="climb-yesterday",
        exercise_type="BOULDERING",
        display_name="SmichOFF Bouldering",
        start_iso="2026-12-26T17:00:00Z",
        end_iso="2026-12-26T18:30:00Z",
        civil_date=(2026, 12, 26),
    )
    yesterday_run = _exercise_point(
        point_id="run-yesterday",
        exercise_type="RUNNING",
        display_name="Morning Run",
        start_iso="2026-12-26T07:00:00Z",
        end_iso="2026-12-26T07:45:00Z",
        civil_date=(2026, 12, 26),
    )
    today_climb = _exercise_point(
        point_id="climb-today-unmerged",
        exercise_type="ROCK_CLIMBING",
        display_name="Half 1",
        start_iso="2026-12-27T10:00:00Z",
        end_iso="2026-12-27T10:30:00Z",
        civil_date=(2026, 12, 27),
    )

    with respx.mock(assert_all_called=False) as mock:
        mock.post(TOKEN_ENDPOINT).mock(return_value=httpx.Response(200, json={"access_token": "acc"}))
        mock.get(f"{GH_BASE}/exercise/dataPoints").mock(
            return_value=httpx.Response(200, json={"dataPoints": [yesterday_climb, yesterday_run, today_climb]})
        )
        hr_route = mock.get(f"{GH_BASE}/heart-rate/dataPoints").mock(
            return_value=httpx.Response(
                200,
                json={
                    "dataPoints": [
                        _hr_point("2026-12-26T17:10:00Z", "130"),
                        _hr_point("2026-12-26T17:40:00Z", "148"),
                    ]
                },
            )
        )
        upload_route = mock.post(f"{ICU_BASE}/athlete/0/activities").mock(
            return_value=httpx.Response(201, json={"id": "i99999", "name": "SmichOFF Bouldering"})
        )
        update_route = mock.put(f"{ICU_BASE}/activity/i99999").mock(
            return_value=httpx.Response(200, json={"id": "i99999", "type": "RockClimbing"})
        )

        with httpx.Client() as http:
            report = run_sync(
                settings,
                date(2026, 12, 25),
                date(2026, 12, 27),
                http,
                sync_wellness=False,
                activities_end=date(2026, 12, 26),  # lag_days=1 -> excludes 2026-12-27
            )

    assert report.activities_sent == 1
    assert len(report.activities) == 1
    assert "SmichOFF Bouldering [RockClimbing]" in report.activities[0]
    assert "2 HR samples" in report.activities[0]
    assert hr_route.call_count == 1
    assert upload_route.call_count == 1
    req = upload_route.calls[0].request
    assert req.url.params["external_id"] == "gh-exercise-climb-yesterday"
    assert req.url.params["name"] == "SmichOFF Bouldering"
    assert b"TrainingCenterDatabase" in req.content
    assert update_route.call_count == 1
    assert update_route.calls[0].request.content == b'{"type":"RockClimbing"}'
