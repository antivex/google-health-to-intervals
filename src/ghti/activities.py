"""Google Health exercise sessions -> Garmin TCX files for intervals.icu.

Reads `exercise` and `heart-rate` data points from Google Health API v4,
filters them by `exerciseType` (e.g. climbing only), builds a valid TCX v2
file with the full heart-rate track, and maps the exercise type to the
corresponding intervals.icu activity type (e.g. `RockClimbing`).
"""

from __future__ import annotations

import hashlib
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

from ghti.mapping import ACTIVITY_SCOPE

TCX_NS = "http://www.garmin.com/xmlschemas/TrainingCenterDatabase/v2"
XSI_NS = "http://www.w3.org/2001/XMLSchema-instance"
TCX_SCHEMA_LOCATION = (
    "http://www.garmin.com/xmlschemas/TrainingCenterDatabase/v2 "
    "http://www.garmin.com/xmlschemas/TrainingCenterDatabasev2.xsd"
)

# Default climbing types in Google Health API v4 (`Exercise.exerciseType` enum).
CLIMBING_TYPES = (
    "CLIMBING",
    "ROCK_CLIMBING",
    "INDOOR_CLIMBING",
    "BOULDERING",
    "ICE_CLIMBING",
)

# Friendly group aliases so users do not have to memorize Google Health's 375
# internal `exerciseType` enum names (exact enum names still work as well).
ACTIVITY_ALIASES: dict[str, tuple[str, ...]] = {
    "CLIMBING": CLIMBING_TYPES,
    "ROCK_CLIMBING": CLIMBING_TYPES,
    "RUN": ("RUNNING", "TREADMILL_RUNNING", "TRAIL_RUNNING"),
    "RUNNING": ("RUNNING", "TREADMILL_RUNNING", "TRAIL_RUNNING"),
    "RIDE": ("CYCLING", "BIKING", "ROAD_CYCLING", "MOUNTAIN_BIKING", "INDOOR_CYCLING", "STATIONARY_BIKE"),
    "CYCLING": ("CYCLING", "BIKING", "ROAD_CYCLING", "MOUNTAIN_BIKING", "INDOOR_CYCLING", "STATIONARY_BIKE"),
    "BIKING": ("CYCLING", "BIKING", "ROAD_CYCLING", "MOUNTAIN_BIKING", "INDOOR_CYCLING", "STATIONARY_BIKE"),
    "SWIM": ("SWIMMING", "POOL_SWIMMING", "OPEN_WATER_SWIMMING"),
    "SWIMMING": ("SWIMMING", "POOL_SWIMMING", "OPEN_WATER_SWIMMING"),
    "WALK": ("WALKING",),
    "HIKE": ("HIKING",),
    "STRENGTH": ("WEIGHTLIFTING", "STRENGTH_TRAINING"),
    "WEIGHTS": ("WEIGHTLIFTING", "STRENGTH_TRAINING"),
}

# Google Health `Exercise.exerciseType` -> intervals.icu `Activity.type`.
GOOGLE_TO_INTERVALS_TYPE: dict[str, str] = {
    "CLIMBING": "RockClimbing",
    "ROCK_CLIMBING": "RockClimbing",
    "INDOOR_CLIMBING": "RockClimbing",
    "BOULDERING": "RockClimbing",
    "ICE_CLIMBING": "RockClimbing",
    "RUNNING": "Run",
    "TREADMILL_RUNNING": "Run",
    "TRAIL_RUNNING": "TrailRun",
    "CYCLING": "Ride",
    "BIKING": "Ride",
    "ROAD_CYCLING": "Ride",
    "MOUNTAIN_BIKING": "MountainBikeRide",
    "INDOOR_CYCLING": "VirtualRide",
    "STATIONARY_BIKE": "VirtualRide",
    "ICE_SKATING": "IceSkate",
    "HIKING": "Hike",
    "WALKING": "Walk",
    "SWIMMING": "Swim",
    "POOL_SWIMMING": "Swim",
    "OPEN_WATER_SWIMMING": "OpenWaterSwim",
    "WEIGHTLIFTING": "WeightTraining",
    "STRENGTH_TRAINING": "WeightTraining",
    "YOGA": "Yoga",
}

# TCX v2 XSD only allows Running, Biking, Other for `<Activity Sport="...">`.
# intervals.icu then receives the exact sport via `PUT /api/v1/activity/{id}`.
INTERVALS_TO_TCX_SPORT: dict[str, str] = {
    "Run": "Running",
    "TrailRun": "Running",
    "Ride": "Biking",
    "MountainBikeRide": "Biking",
    "VirtualRide": "Biking",
}

# Scope required for both `exercise` and `heart-rate` data types.
EXERCISE_SCOPE = ACTIVITY_SCOPE


@dataclass(frozen=True)
class HeartRateSample:
    time: datetime  # UTC
    bpm: int


@dataclass(frozen=True)
class Exercise:
    external_id: str
    exercise_type: str
    display_name: str
    start_time: datetime  # UTC
    end_time: datetime  # UTC
    civil_date: date
    active_seconds: float
    calories_kcal: float | None = None
    distance_meters: float | None = None
    elevation_gain_meters: float | None = None
    average_hr: int | None = None
    notes: str = ""

    @property
    def intervals_type(self) -> str:
        return GOOGLE_TO_INTERVALS_TYPE.get(self.exercise_type.upper(), "Other")

    @property
    def tcx_sport(self) -> str:
        return INTERVALS_TO_TCX_SPORT.get(self.intervals_type, "Other")

    @property
    def filename(self) -> str:
        stamp = self.start_time.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
        slug = self.exercise_type.lower() or "activity"
        return f"{stamp}_{slug}.tcx"

    def summary_line(self, hr_count: int) -> str:
        minutes = round(self.active_seconds / 60)
        hours, mins = divmod(minutes, 60)
        duration = f"{hours}h {mins:02d}m" if hours else f"{mins}m"
        hr_part = f"{hr_count} HR samples" if hr_count else "no HR stream"
        return f"{self.civil_date}: {self.display_name} [{self.intervals_type}] ({duration}, {hr_part})"


def _parse_iso_utc(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _parse_civil_date(civil: Any, fallback: datetime) -> date:
    if isinstance(civil, dict):
        d = civil.get("date")
        if isinstance(d, dict):
            try:
                return date(int(d["year"]), int(d["month"]), int(d["day"]))
            except (KeyError, TypeError, ValueError):
                pass
    return fallback.date()


def _parse_duration_seconds(value: Any) -> float | None:
    """Parse a protobuf Duration string like '5400s' or '5400.5s'."""
    if not isinstance(value, str) or not value.endswith("s"):
        return None
    try:
        seconds = float(value[:-1])
    except ValueError:
        return None
    return seconds if seconds > 0 else None


def _number(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _pretty_type(exercise_type: str) -> str:
    return exercise_type.replace("_", " ").strip().title() or "Activity"


def _external_id(point: dict, start_time: datetime, exercise_type: str) -> str:
    name = point.get("name")
    if isinstance(name, str) and name.strip():
        tail = name.strip().rsplit("/", 1)[-1]
        if tail:
            return f"gh-exercise-{tail}"
    digest = hashlib.sha256(f"{start_time.isoformat()}|{exercise_type}".encode()).hexdigest()[:16]
    return f"gh-exercise-{digest}"


def parse_exercise(point: dict) -> Exercise | None:
    """Turn one Google Health `exercise` DataPoint into an Exercise, or None if unusable."""
    ex = point.get("exercise")
    if not isinstance(ex, dict):
        return None
    interval = ex.get("interval")
    if not isinstance(interval, dict):
        return None
    start_time = _parse_iso_utc(interval.get("startTime"))
    end_time = _parse_iso_utc(interval.get("endTime"))
    if start_time is None or end_time is None or end_time <= start_time:
        return None

    exercise_type = str(ex.get("exerciseType") or "OTHER").strip().upper()
    display_name = str(ex.get("displayName") or "").strip() or _pretty_type(exercise_type)
    notes = str(ex.get("notes") or "").strip()
    civil_date = _parse_civil_date(interval.get("civilStartTime"), start_time)

    wall_seconds = (end_time - start_time).total_seconds()
    active_seconds = _parse_duration_seconds(ex.get("activeDuration")) or wall_seconds

    summary = ex.get("metricsSummary") if isinstance(ex.get("metricsSummary"), dict) else {}
    calories = _number(summary.get("caloriesKcal"))
    if calories is not None and calories < 0:
        calories = None
    dist_mm = _number(summary.get("distanceMillimeters"))
    distance_meters = (dist_mm / 1000.0) if (dist_mm is not None and dist_mm >= 0) else None
    elev_mm = _number(summary.get("elevationGainMillimeters"))
    elevation_gain_meters = (elev_mm / 1000.0) if (elev_mm is not None and elev_mm >= 0) else None
    avg_hr_num = _number(summary.get("averageHeartRateBeatsPerMinute"))
    average_hr = round(avg_hr_num) if (avg_hr_num is not None and 20 <= avg_hr_num <= 260) else None

    return Exercise(
        external_id=_external_id(point, start_time, exercise_type),
        exercise_type=exercise_type,
        display_name=display_name,
        start_time=start_time,
        end_time=end_time,
        civil_date=civil_date,
        active_seconds=active_seconds,
        calories_kcal=calories,
        distance_meters=distance_meters,
        elevation_gain_meters=elevation_gain_meters,
        average_hr=average_hr,
        notes=notes,
    )


def parse_heart_rate(point: dict) -> HeartRateSample | None:
    """Turn one Google Health `heart-rate` DataPoint into a HeartRateSample."""
    hr = point.get("heartRate")
    if not isinstance(hr, dict):
        return None
    bpm_num = _number(hr.get("beatsPerMinute"))
    if bpm_num is None or not (20 <= bpm_num <= 260):
        return None
    sample_time = hr.get("sampleTime")
    if not isinstance(sample_time, dict):
        return None
    ts = _parse_iso_utc(sample_time.get("physicalTime"))
    if ts is None:
        return None
    return HeartRateSample(time=ts, bpm=round(bpm_num))


def parse_activity_types(raw: str) -> tuple[str, ...]:
    """Parse a comma-separated list of activity aliases or Google Health exerciseType names."""
    if not raw or not raw.strip():
        return ()
    items: list[str] = []
    for part in raw.split(","):
        cleaned = part.strip().upper().replace(" ", "_").replace("-", "_")
        if not cleaned:
            continue
        expanded = ACTIVITY_ALIASES.get(cleaned, (cleaned,))
        for name in expanded:
            if name not in items:
                items.append(name)
    return tuple(items)


def matches_filter(exercise: Exercise, allowed_types: tuple[str, ...]) -> bool:
    """True when `exercise` passes the configured `allowed_types` filter."""
    if not allowed_types:
        return False
    upper = {t.upper() for t in allowed_types}
    if "*" in upper or "ALL" in upper:
        return True
    expanded: set[str] = set()
    for token in upper:
        expanded.update(ACTIVITY_ALIASES.get(token, (token,)))
    return exercise.exercise_type.upper() in expanded


def _tcx_timestamp(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def build_tcx(exercise: Exercise, hr_samples: list[HeartRateSample]) -> bytes:
    """Build a Garmin TCX v2 XML document for `exercise` and its heart-rate stream."""
    ET.register_namespace("", TCX_NS)
    ET.register_namespace("xsi", XSI_NS)

    root = ET.Element(
        f"{{{TCX_NS}}}TrainingCenterDatabase",
        {f"{{{XSI_NS}}}schemaLocation": TCX_SCHEMA_LOCATION},
    )
    activities_el = ET.SubElement(root, f"{{{TCX_NS}}}Activities")
    activity_el = ET.SubElement(activities_el, f"{{{TCX_NS}}}Activity", {"Sport": exercise.tcx_sport})
    ET.SubElement(activity_el, f"{{{TCX_NS}}}Id").text = _tcx_timestamp(exercise.start_time)

    lap_el = ET.SubElement(activity_el, f"{{{TCX_NS}}}Lap", {"StartTime": _tcx_timestamp(exercise.start_time)})
    ET.SubElement(lap_el, f"{{{TCX_NS}}}TotalTimeSeconds").text = f"{exercise.active_seconds:.1f}"
    ET.SubElement(lap_el, f"{{{TCX_NS}}}DistanceMeters").text = f"{exercise.distance_meters or 0.0:.1f}"
    if exercise.calories_kcal is not None:
        ET.SubElement(lap_el, f"{{{TCX_NS}}}Calories").text = str(round(exercise.calories_kcal))

    # Keep only samples inside [start_time, end_time], ordered chronologically.
    in_window = sorted(
        (s for s in hr_samples if exercise.start_time <= s.time <= exercise.end_time),
        key=lambda s: s.time,
    )

    if in_window:
        avg_hr = round(sum(s.bpm for s in in_window) / len(in_window))
        max_hr = max(s.bpm for s in in_window)
    else:
        avg_hr = exercise.average_hr
        max_hr = None

    if avg_hr is not None:
        avg_el = ET.SubElement(lap_el, f"{{{TCX_NS}}}AverageHeartRateBpm")
        ET.SubElement(avg_el, f"{{{TCX_NS}}}Value").text = str(avg_hr)
    if max_hr is not None:
        max_el = ET.SubElement(lap_el, f"{{{TCX_NS}}}MaximumHeartRateBpm")
        ET.SubElement(max_el, f"{{{TCX_NS}}}Value").text = str(max_hr)

    ET.SubElement(lap_el, f"{{{TCX_NS}}}Intensity").text = "Active"
    ET.SubElement(lap_el, f"{{{TCX_NS}}}TriggerMethod").text = "Manual"

    track_el = ET.SubElement(lap_el, f"{{{TCX_NS}}}Track")
    if in_window:
        for sample in in_window:
            tp = ET.SubElement(track_el, f"{{{TCX_NS}}}Trackpoint")
            ET.SubElement(tp, f"{{{TCX_NS}}}Time").text = _tcx_timestamp(sample.time)
            hr_el = ET.SubElement(tp, f"{{{TCX_NS}}}HeartRateBpm")
            ET.SubElement(hr_el, f"{{{TCX_NS}}}Value").text = str(sample.bpm)
    else:
        # Emit start & end trackpoints so parsers always compute exact activity duration.
        for ts in (exercise.start_time, exercise.end_time):
            tp = ET.SubElement(track_el, f"{{{TCX_NS}}}Trackpoint")
            ET.SubElement(tp, f"{{{TCX_NS}}}Time").text = _tcx_timestamp(ts)
            if avg_hr is not None:
                hr_el = ET.SubElement(tp, f"{{{TCX_NS}}}HeartRateBpm")
                ET.SubElement(hr_el, f"{{{TCX_NS}}}Value").text = str(avg_hr)

    if exercise.notes:
        ET.SubElement(activity_el, f"{{{TCX_NS}}}Notes").text = exercise.notes

    return ET.tostring(root, encoding="utf-8", xml_declaration=True)
