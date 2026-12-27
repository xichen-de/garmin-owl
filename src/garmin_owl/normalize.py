"""Defensive, token-conscious normalization of private Garmin API responses."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime, timedelta, timezone
from datetime import date as date_value
from typing import Any

from .models import (
    SKIN_TEMPERATURE_BASIS,
    ActivityDetail,
    ActivityLap,
    ActivitySummary,
    AvailabilityNotice,
    BodyBatterySummary,
    BodyCompositionEntry,
    CycleSummary,
    DailySummary,
    HeartRateZoneProfile,
    HrvSummary,
    PowerZoneProfile,
    RunningTolerance,
    RunningTolerancePoint,
    SleepSummary,
    StressSummary,
    TimePoint,
    TrainingLoad,
    TrainingReadiness,
    TrainingZones,
)
from .notices import (
    DATE_MISMATCH,
    MISSING_OR_UNSUPPORTED,
    body_battery_notice,
    cycle_derived_notices,
    cycle_notices,
    unavailable_source_notice,
    unlabeled_status_notice,
)

MAX_TIMESERIES_POINTS = 48
# Garmin Connect's five "How did you feel?" choices, stored as 0-100 in steps of 25.
WORKOUT_FEEL_LABELS = {0: "very weak", 25: "weak", 50: "normal", 75: "strong", 100: "very strong"}
MAX_ACTIVITY_LAPS = 200


def _map(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _list(value: Any) -> list[Any]:
    return list(value) if isinstance(value, list | tuple) else []


def _first(data: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        value = data.get(key)
        if value is not None:
            return value
    return None


def _number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _rounded(value: Any, digits: int) -> float | None:
    number = _number(value)
    # Adding 0.0 turns a rounded -0.0 into 0.0.
    return round(number, digits) + 0.0 if number is not None else None


def hours_from_minutes(value: Any) -> float | None:
    minutes = _number(value)
    return round(minutes / 60, 1) + 0.0 if minutes is not None else None


def _measured(value: Any, digits: int | None = None) -> float | None:
    """A quantity that is never truly zero when recorded, such as distance, speed, or power.

    Garmin reports 0.0 for metrics an activity did not measure (an indoor workout's distance,
    a ride without a power meter); that is absence, not a measured zero.
    """
    number = _number(value)
    if number is None or number <= 0:
        return None
    return round(number, digits) if digits is not None else number


def _integer(value: Any) -> int | None:
    number = _number(value)
    return round(number) if number is not None else None


def _text(value: Any) -> str | None:
    return str(value) if value not in (None, "") else None


def _perceived_effort(value: Any) -> float | None:
    """Garmin stores RPE 1-10 multiplied by ten; anything off that scale is not reported."""
    number = _number(value)
    return round(number / 10, 1) if number is not None and 10 <= number <= 100 else None


def _workout_feel(value: Any) -> str | None:
    code = _integer(value)
    return WORKOUT_FEEL_LABELS.get(code) if code is not None else None


def _note(value: Any) -> str | None:
    """Return user-written text exactly as entered; blank or non-text values mean no note."""
    return value if isinstance(value, str) and value.strip() else None


def _nested(data: Mapping[str, Any], *path: str) -> Mapping[str, Any]:
    current: Any = data
    for key in path:
        current = _map(current).get(key)
    return _map(current)


# A UTC offset is a whole number of quarter hours within +/-14 hours; Garmin's Local and GMT
# values that disagree by anything else are not a usable pair.
_MAX_UTC_OFFSET = timedelta(hours=14)
_OFFSET_STEP = timedelta(minutes=15)


def _clock(value: Any) -> datetime | None:
    """Parse a Garmin clock reading: epoch seconds/milliseconds or an ISO-like string.

    The result is naive unless the source carried its own offset: whether it is UTC or local
    wall time depends on which Garmin field it came from (``*GMT`` or ``*Local``).
    """
    if value is None or isinstance(value, bool):
        return None
    number: float | None
    if isinstance(value, str):
        text = value.strip()
        if not text.lstrip("-").isdigit():
            try:
                # Accepts Garmin's "2026-10-10T05:00:29.0" and "2026-10-10 07:30:00" forms.
                return datetime.fromisoformat(text.replace("Z", "+00:00"))
            except ValueError:
                return None
        number = float(text)
    else:
        number = _number(value)
        if number is None:
            return None
    seconds = number / 1000 if abs(number) > 10_000_000_000 else number
    try:
        return datetime.fromtimestamp(seconds, tz=UTC).replace(tzinfo=None)
    except (OSError, OverflowError, ValueError):
        return None


def local_iso(gmt: Any = None, local: Any = None) -> str | None:
    """Render a Garmin instant as ISO 8601 with an explicit UTC offset.

    Garmin encodes local wall-clock time as if it were UTC (``*TimestampLocal`` epochs and
    ``*Local`` strings), so reading such a value as UTC shifts it by the user's offset. The
    instant always comes from the true ``GMT`` value. Its offset is the one Garmin recorded for
    the device at that moment (Local minus GMT), which keeps the wall time identical to Garmin
    Connect even while travelling; without a usable Local value it is this computer's time zone
    for that instant, so DST transitions are handled per timestamp. A Local value alone is read
    as wall time in this computer's time zone.
    """
    instant, wall = _clock(gmt), _clock(local)
    if instant is not None and instant.tzinfo is None:
        utc_instant = instant.replace(tzinfo=UTC)
        if wall is not None and wall.tzinfo is None:
            offset = wall - instant
            if abs(offset) <= _MAX_UTC_OFFSET and offset % _OFFSET_STEP == timedelta(0):
                return utc_instant.astimezone(timezone(offset)).isoformat(timespec="seconds")
        return utc_instant.astimezone().isoformat(timespec="seconds")
    if instant is not None:
        return instant.isoformat(timespec="seconds")
    if wall is not None:
        # A naive datetime's astimezone() interprets it as this computer's local time.
        return wall.astimezone().isoformat(timespec="seconds")
    return None


def decimate_points(points: Sequence[Any], cap: int = MAX_TIMESERIES_POINTS) -> list[Any]:
    """Keep endpoints and evenly sampled points, never returning more than ``cap``."""
    if cap < 2:
        raise ValueError("cap must be at least 2")
    if len(points) <= cap:
        return list(points)
    last = len(points) - 1
    indexes = sorted({round(i * last / (cap - 1)) for i in range(cap)})
    return [points[index] for index in indexes]


def _points(raw: Any, cap: int | None = MAX_TIMESERIES_POINTS) -> list[TimePoint]:
    parsed: list[TimePoint] = []
    for item in _list(raw):
        local: Any = None
        if isinstance(item, list | tuple) and len(item) >= 2:
            # Garmin's value arrays carry true UTC epoch milliseconds.
            timestamp, value = item[0], item[1]
        elif isinstance(item, Mapping):
            timestamp = _first(item, "timestamp", "startGMT", "startTimeGMT", "readingTimeGMT")
            local = _first(item, "readingTimeLocal", "startTimeLocal", "startLocal")
            if timestamp is None and local is None:
                timestamp = item.get("calendarDate")
            value = _first(item, "value", "bodyBattery", "stressLevel", "hrvValue")
        else:
            continue
        number = _number(value)
        rendered = local_iso(timestamp, local) or _text(timestamp)
        if rendered is not None and number is not None and number >= 0:
            parsed.append(TimePoint(timestamp=rendered, value=number))
    return decimate_points(parsed, cap) if cap is not None else parsed


def normalize_daily_summary(raw: Any, date: str) -> DailySummary:
    data = _map(raw)
    return DailySummary(
        date=date,
        steps=_integer(_first(data, "totalSteps", "steps")),
        distance_m=_rounded(_first(data, "totalDistanceMeters", "distanceInMeters"), 1),
        active_calories_kcal=_number(_first(data, "activeKilocalories", "activeCalories")),
        total_calories_kcal=_number(_first(data, "totalKilocalories", "totalCalories")),
        resting_hr_bpm=_integer(_first(data, "restingHeartRate", "restingHR")),
        min_hr_bpm=_integer(_first(data, "minHeartRate", "minHr")),
        max_hr_bpm=_integer(_first(data, "maxHeartRate", "maxHr")),
        average_stress=_integer(_first(data, "averageStressLevel", "averageStress")),
        max_stress=_integer(_first(data, "maxStressLevel", "maxStress")),
        body_battery_charged=_integer(
            _first(data, "bodyBatteryChargedValue", "bodyBatteryCharged")
        ),
        body_battery_drained=_integer(
            _first(data, "bodyBatteryDrainedValue", "bodyBatteryDrained")
        ),
        # Garmin names both fields as floor counts. They are estimates and can be fractional;
        # do not mislabel the descending value as metres or coerce it to an integer.
        floors_ascended=_rounded(_first(data, "floorsAscended", "floorsClimbed"), 2),
        floors_descended=_rounded(data.get("floorsDescended"), 2),
        floors_unit=(
            "floors"
            if _first(data, "floorsAscended", "floorsClimbed", "floorsDescended") is not None
            else None
        ),
        moderate_intensity_minutes=_integer(data.get("moderateIntensityMinutes")),
        vigorous_intensity_minutes=_integer(data.get("vigorousIntensityMinutes")),
        active_seconds=_integer(data.get("activeSeconds")),
        highly_active_seconds=_integer(data.get("highlyActiveSeconds")),
        sedentary_seconds=_integer(data.get("sedentarySeconds")),
        daily_step_goal=_integer(data.get("dailyStepGoal")),
        intensity_minutes_goal=_integer(data.get("intensityMinutesGoal")),
        last_seven_days_avg_resting_hr_bpm=_integer(data.get("lastSevenDaysAvgRestingHeartRate")),
        body_battery_during_sleep=_integer(data.get("bodyBatteryDuringSleep")),
        body_battery_at_wake=_integer(data.get("bodyBatteryAtWakeTime")),
        average_waking_respiration=_rounded(data.get("avgWakingRespirationValue"), 1),
        highest_respiration=_rounded(data.get("highestRespirationValue"), 1),
        lowest_respiration=_rounded(data.get("lowestRespirationValue"), 1),
        average_spo2_percent=_rounded(data.get("averageSpo2"), 1),
        lowest_spo2_percent=_rounded(data.get("lowestSpo2"), 1),
    )


def normalize_sleep(raw: Any, date: str) -> SleepSummary:
    root = _map(raw)
    data = _nested(root, "dailySleepDTO") or root
    scores = _nested(data, "sleepScores")
    overall = _nested(scores, "overall")
    score = _first(data, "sleepScore", "overallSleepScore")
    if score is None:
        score = _first(overall, "value", "score")
    sleep_need = _map(root.get("sleepNeed")) or _map(data.get("sleepNeed"))
    score_feedback = _nested(root, "sleepScores", "overall") or overall
    skin_temperature = _rounded(_first(root, "avgSkinTempDeviationC", "skinTempC"), 2)
    return SleepSummary(
        date=date,
        sleep_score=_integer(score),
        total_sleep_seconds=_integer(_first(data, "sleepTimeSeconds", "totalSleepSeconds")),
        deep_sleep_seconds=_integer(_first(data, "deepSleepSeconds", "deepSleepDuration")),
        light_sleep_seconds=_integer(_first(data, "lightSleepSeconds", "lightSleepDuration")),
        rem_sleep_seconds=_integer(_first(data, "remSleepSeconds", "remSleepDuration")),
        awake_seconds=_integer(_first(data, "awakeSleepSeconds", "awakeTimeSeconds")),
        sleep_start=local_iso(
            data.get("sleepStartTimestampGMT"),
            _first(data, "sleepStartTimestampLocal", "sleepStartTimeLocal"),
        ),
        sleep_end=local_iso(
            data.get("sleepEndTimestampGMT"),
            _first(data, "sleepEndTimestampLocal", "sleepEndTimeLocal"),
        ),
        average_respiration=_rounded(
            _first(data, "averageRespirationValue", "averageRespiration"), 1
        ),
        lowest_respiration=_rounded(_first(data, "lowestRespirationValue", "lowestRespiration"), 1),
        highest_respiration=_rounded(
            _first(data, "highestRespirationValue", "highestRespiration"), 1
        ),
        average_spo2_percent=_rounded(_first(data, "averageSpO2Value", "averageSpo2"), 1),
        lowest_spo2_percent=_rounded(_first(data, "lowestSpO2Value", "lowestSpo2"), 1),
        average_hr_bpm=_rounded(_first(data, "avgHeartRate", "averageHeartRate"), 1),
        average_stress=_rounded(_first(data, "avgSleepStress", "averageSleepStress"), 1),
        nap_seconds=_integer(_first(data, "napTimeSeconds", "napSeconds")),
        awake_count=_integer(data.get("awakeCount")),
        restless_moments_count=_integer(
            _first(root, "restlessMomentsCount", "restlessMomentCount")
        ),
        sleep_need_minutes=_integer(_first(sleep_need, "actual", "sleepNeed")),
        sleep_need_baseline_minutes=_integer(sleep_need.get("baseline")),
        sleep_need_feedback=_text(_first(sleep_need, "feedback", "feedbackPhrase")),
        sleep_alignment_status=_text(
            _first(root, "sleepAlignmentStatus", "sleepWindowConfirmationType")
        ),
        skin_temperature_deviation_c=skin_temperature,
        skin_temperature_calibration_days=_integer(root.get("skinTempCalibrationDays")),
        skin_temperature_basis=(SKIN_TEMPERATURE_BASIS if skin_temperature is not None else None),
        body_battery_change=_integer(
            root.get("bodyBatteryChange")
            if root.get("bodyBatteryChange") is not None
            else data.get("bodyBatteryChange")
        ),
        sleep_score_feedback=_text(_first(score_feedback, "feedback", "qualifierKey", "quality")),
    )


def normalize_hrv(raw: Any, date: str, *, include_timeseries: bool = False) -> HrvSummary:
    root = _map(raw)
    summary = _nested(root, "hrvSummary") or root
    baseline = _nested(summary, "baseline") or _nested(root, "baseline")
    readings = _points(root.get("hrvReadings")) if include_timeseries else None
    return HrvSummary(
        date=date,
        status=_text(_first(summary, "status", "hrvStatus")),
        nightly_average_ms=_number(_first(summary, "nightlyAverage", "nightlyAvg")),
        weekly_average_ms=_number(_first(summary, "weeklyAvg", "weeklyAverage")),
        last_night_average_ms=_number(_first(summary, "lastNightAvg", "lastNightAverage")),
        baseline_low_ms=_number(_first(baseline, "lowUpper", "balancedLow", "low")),
        baseline_high_ms=_number(_first(baseline, "balancedUpper", "balancedHigh", "high")),
        timeseries=readings or None,
    )


def normalize_training_readiness(raw: Any, date: str) -> TrainingReadiness:
    entries = [_map(item) for item in _list(raw)]
    if not entries and isinstance(raw, Mapping):
        entries = [_map(raw)]
    if not entries:
        return TrainingReadiness(date=date)
    morning = next((x for x in entries if x.get("inputContext") == "AFTER_WAKEUP_RESET"), None)
    data = morning or max(
        entries, key=lambda x: str(x.get("timestampLocal") or x.get("timestamp") or "")
    )
    return TrainingReadiness(
        date=date,
        score=_integer(data.get("score")),
        level=_text(_first(data, "scoreFeedback", "level", "rating")),
        feedback=_text(_first(data, "feedbackLong", "feedbackShort", "feedback")),
        # Garmin's readiness ``timestamp`` is GMT without a zone marker.
        timestamp=local_iso(data.get("timestamp"), data.get("timestampLocal")),
        sleep_score=_integer(data.get("sleepScore")),
        hrv_factor_percent=_number(_first(data, "hrvFactorPercent", "hrvFactor")),
        acute_load_factor_percent=_number(
            _first(
                data,
                "acwrFactorPercent",
                "acuteLoadFactorPercent",
                "acuteLoadFactor",
            )
        ),
        sleep_history_factor_percent=_number(
            _first(data, "sleepHistoryFactorPercent", "sleepHistoryFactor")
        ),
        stress_history_factor_percent=_number(
            _first(data, "stressHistoryFactorPercent", "stressHistoryFactor")
        ),
        recovery_time_hours=hours_from_minutes(_first(data, "recoveryTime", "recoveryTimeMinutes")),
        hrv_factor_feedback=_text(data.get("hrvFactorFeedback")),
        acute_load_factor_feedback=_text(data.get("acwrFactorFeedback")),
        sleep_history_factor_feedback=_text(data.get("sleepHistoryFactorFeedback")),
        sleep_score_factor_feedback=_text(data.get("sleepScoreFactorFeedback")),
        stress_history_factor_feedback=_text(data.get("stressHistoryFactorFeedback")),
        recovery_time_factor_feedback=_text(data.get("recoveryTimeFactorFeedback")),
        recovery_time_change_phrase=_text(data.get("recoveryTimeChangePhrase")),
    )


def normalize_training_readiness_range(raw: Any) -> dict[str, TrainingReadiness]:
    """Readiness per day; Garmin lists several calculations a day, chosen as for one day."""
    days: dict[str, list[Any]] = {}
    for item in _list(raw):
        cdate = _text(_map(item).get("calendarDate"))
        if cdate is not None:
            days.setdefault(cdate, []).append(item)
    return {cdate: normalize_training_readiness(rows, cdate) for cdate, rows in days.items()}


def normalize_body_battery(
    raw: Any, date: str, *, include_timeseries: bool = False
) -> BodyBatterySummary:
    entries = [_map(item) for item in _list(raw)]
    if not entries and isinstance(raw, Mapping):
        entries = [_map(raw)]
    # Garmin's Body Battery read is range-shaped and can answer with neighbouring days.  A record
    # for another date must not be reported as this date's, so it is discarded and disclosed.
    matching = [item for item in entries if _text(item.get("date")) in (None, date)]
    if not matching:
        return BodyBatterySummary(
            date=date,
            availability=[
                body_battery_notice(DATE_MISMATCH if entries else MISSING_OR_UNSUPPORTED, date)
            ],
        )
    data = matching[0]
    all_points = _points(
        _first(data, "bodyBatteryValuesArray", "bodyBatteryValues", "values"), cap=None
    )
    values = [float(point.value) for point in all_points]
    points = decimate_points(all_points, MAX_TIMESERIES_POINTS)
    return BodyBatterySummary(
        date=date,
        charged=_integer(data.get("charged")),
        drained=_integer(data.get("drained")),
        start_level=_integer(values[0]) if values else _integer(data.get("startLevel")),
        end_level=_integer(values[-1]) if values else _integer(data.get("endLevel")),
        highest_level=_integer(max(values)) if values else _integer(data.get("highestLevel")),
        lowest_level=_integer(min(values)) if values else _integer(data.get("lowestLevel")),
        timeseries=points if include_timeseries and points else None,
    )


def normalize_stress(raw: Any, date: str, *, include_timeseries: bool = False) -> StressSummary:
    data = _map(raw)
    points = _points(_first(data, "stressValuesArray", "stressValues", "values"))
    return StressSummary(
        date=date,
        average_stress=_integer(_first(data, "avgStressLevel", "averageStressLevel")),
        max_stress=_integer(_first(data, "maxStressLevel", "maxStress")),
        stress_duration_seconds=_integer(data.get("stressDuration")),
        rest_duration_seconds=_integer(data.get("restStressDuration")),
        low_duration_seconds=_integer(data.get("lowStressDuration")),
        medium_duration_seconds=_integer(data.get("mediumStressDuration")),
        high_duration_seconds=_integer(data.get("highStressDuration")),
        timeseries=points if include_timeseries and points else None,
    )


def _activity_type(data: Mapping[str, Any]) -> str | None:
    # Activity lists use activityType; get_activity currently uses activityTypeDTO.
    raw = _first(data, "activityType", "activityTypeDTO")
    if isinstance(raw, Mapping):
        return _text(_first(raw, "typeKey", "typeId", "parentTypeId"))
    return _text(raw)


def normalize_activity(raw: Any) -> ActivitySummary:
    data = _map(raw)
    activity_id = _integer(_first(data, "activityId", "activityID", "id"))
    if activity_id is None or activity_id <= 0:
        raise ValueError("Garmin activity response is missing a valid activity ID")
    return ActivitySummary(
        activity_id=activity_id,
        name=_text(_first(data, "activityName", "name")),
        start_time=local_iso(
            _first(data, "startTimeGMT", "beginTimestamp"), data.get("startTimeLocal")
        ),
        activity_type=_activity_type(data),
        duration_seconds=_rounded(_first(data, "duration", "durationSeconds"), 2),
        elapsed_seconds=_rounded(_first(data, "elapsedDuration", "elapsedDurationSeconds"), 2),
        distance_m=_measured(_first(data, "distance", "distanceMeters"), 1),
        calories_kcal=_number(_first(data, "calories", "caloriesKcal")),
        resting_calories_kcal=_measured(data.get("bmrCalories")),
        average_hr_bpm=_rounded(_first(data, "averageHR", "averageHeartRate"), 1),
        max_hr_bpm=_rounded(_first(data, "maxHR", "maxHeartRate"), 1),
        average_speed_mps=_measured(_first(data, "averageSpeed", "averageSpeedMetersPerSecond"), 3),
        elevation_gain_m=_rounded(_first(data, "elevationGain", "gainElevation"), 1),
        average_cadence=_measured(
            _first(
                data,
                "averageRunningCadenceInStepsPerMinute",
                "averageBikingCadenceInRevPerMinute",
                "averageSwimCadenceInStrokesPerMinute",
                "averageCadence",
            )
        ),
        average_power_w=_measured(_first(data, "avgPower", "averagePower")),
        moving_duration_seconds=_measured(
            _first(data, "movingDuration", "movingDurationSeconds"), 2
        ),
        average_moving_speed_mps=_measured(data.get("averageMovingSpeed"), 3),
        elevation_loss_m=_rounded(data.get("elevationLoss"), 1),
        # Garmin reports stride length in centimetres despite the unitless key.
        average_stride_length_m=_measured(
            (_number(_first(data, "avgStrideLength", "averageStrideLength")) or 0) / 100, 3
        ),
        steps=_integer(data.get("steps")),
        recovery_hr_bpm=_integer(_first(data, "recoveryHeartRate", "recoveryHR")),
        # Garmin's 0 means no estimate was made, not that no sweat was lost.
        estimated_sweat_loss_ml=_measured(data.get("waterEstimated"), 0),
        body_battery_change=_integer(data.get("differenceBodyBattery")),
        average_respiration=_rounded(
            _first(data, "avgRespirationRate", "averageRespirationRate"), 1
        ),
        lowest_respiration=_rounded(_first(data, "minRespirationRate", "lowestRespirationRate"), 1),
        highest_respiration=_rounded(
            _first(data, "maxRespirationRate", "highestRespirationRate"), 1
        ),
        max_cadence=_measured(_first(data, "maxRunCadence", "maxBikeCadence", "maxCadence")),
        max_power_w=_measured(_first(data, "maxPower", "maximumPower")),
        normalized_power_w=_measured(_first(data, "normPower", "normalizedPower")),
        training_stress_score=_number(data.get("trainingStressScore")),
        intensity_factor=_number(data.get("intensityFactor")),
        activity_training_load=_rounded(data.get("activityTrainingLoad"), 1),
        vo2_max=_rounded(_first(data, "vO2MaxValue", "vo2MaxValue", "vo2Max"), 1),
        moderate_intensity_minutes=_integer(data.get("moderateIntensityMinutes")),
        vigorous_intensity_minutes=_integer(data.get("vigorousIntensityMinutes")),
        aerobic_training_effect=_rounded(
            _first(data, "aerobicTrainingEffect", "trainingEffect"), 1
        ),
        anaerobic_training_effect=_rounded(data.get("anaerobicTrainingEffect"), 1),
        training_effect_label=_text(
            _first(data, "aerobicTrainingEffectMessage", "trainingEffectLabel")
        ),
        anaerobic_training_effect_label=_text(data.get("anaerobicTrainingEffectMessage")),
        primary_benefit=_text(data.get("trainingEffectLabel")),
        hr_zones_seconds={
            f"zone_{zone}": seconds
            for zone in range(1, 6)
            if (seconds := _number(data.get(f"hrTimeInZone_{zone}"))) is not None
        }
        or None,
        # Both the activity list and get_activity carry the note as a root ``description``
        # string and omit the key entirely when the activity has none.
        description=_note(data.get("description")),
        # Only get_activity carries the ratings (in summaryDTO); the activity list omits them.
        perceived_effort=_perceived_effort(data.get("directWorkoutRpe")),
        feel=_workout_feel(data.get("directWorkoutFeel")),
    )


def normalize_activities(raw: Any, limit: int | None = None) -> list[ActivitySummary]:
    result: list[ActivitySummary] = []
    for item in _list(raw)[:limit]:
        try:
            result.append(normalize_activity(item))
        except ValueError:
            continue
    return result


def _zones(raw: Any) -> dict[str, float]:
    result: dict[str, float] = {}
    if isinstance(raw, Mapping):
        for label, value in raw.items():
            seconds = _number(value)
            if seconds is not None:
                result[str(label)] = seconds
        if result:
            return result
        items: Iterable[Any] = raw.values()
    else:
        items = _list(raw)
    for index, item in enumerate(items, 1):
        data = _map(item)
        seconds = _number(_first(data, "secsInZone", "seconds", "duration"))
        if seconds is not None:
            label = _text(_first(data, "zoneNumber", "zone", "name")) or str(index)
            result[f"zone_{label}"] = seconds
    return result


def _zone_floors(raw: Any) -> dict[str, int] | None:
    """Garmin's zoneLowBoundary per zone, as applied to this activity."""
    floors = {}
    for index, item in enumerate(_list(raw), 1):
        data = _map(item)
        low = _integer(data.get("zoneLowBoundary"))
        if low is not None and low > 0:
            label = _text(_first(data, "zoneNumber", "zone")) or str(index)
            floors[f"zone_{label}"] = low
    return floors or None


def normalize_activity_detail(
    raw: Any, laps_raw: Any = None, hr_zones_raw: Any = None, power_zones_raw: Any = None
) -> ActivityDetail:
    data = _map(raw)
    nested_summary = _map(data.get("summaryDTO"))
    # Current Garmin responses can keep identity/type at the root while putting
    # metrics in summaryDTO. Merge both shapes instead of discarding root fields.
    summary_data = {**data, **nested_summary} if nested_summary else data
    summary = normalize_activity(summary_data)
    # List summaries expose these aggregates directly. ActivityDetail already has dedicated
    # top-level fields for them, so avoid sending the same values twice on detail reads.
    detail_summary = summary.model_copy(
        update={
            "aerobic_training_effect": None,
            "anaerobic_training_effect": None,
            "training_effect_label": None,
            "hr_zones_seconds": None,
        }
    )
    lap_items = _list(laps_raw) or _list(data.get("lapDTOs"))
    laps = [
        ActivityLap(
            lap_index=_integer(_first(item_map, "lapIndex", "lapNumber", "messageIndex")),
            start_time=local_iso(item_map.get("startTimeGMT"), item_map.get("startTimeLocal")),
            duration_seconds=_rounded(_first(item_map, "duration", "durationSeconds"), 2),
            distance_m=_measured(_first(item_map, "distance", "distanceMeters"), 1),
            average_hr_bpm=_rounded(_first(item_map, "averageHR", "averageHeartRate"), 1),
            max_hr_bpm=_rounded(_first(item_map, "maxHR", "maxHeartRate"), 1),
            average_cadence=_measured(_first(item_map, "averageCadence", "avgCadence")),
            average_power_w=_measured(_first(item_map, "avgPower", "averagePower")),
        )
        for item_map in (_map(item) for item in lap_items[:MAX_ACTIVITY_LAPS])
    ]
    return ActivityDetail(
        summary=detail_summary,
        training_effect_aerobic=_rounded(
            _first(summary_data, "aerobicTrainingEffect", "trainingEffect"), 1
        ),
        training_effect_anaerobic=_rounded(summary_data.get("anaerobicTrainingEffect"), 1),
        training_effect_label=_text(
            _first(summary_data, "aerobicTrainingEffectMessage", "trainingEffectLabel")
        ),
        laps=laps,
        hr_zones_seconds=(hr_zones := _zones(hr_zones_raw or data.get("heartRateDTOs"))),
        power_zones_seconds=_zones(power_zones_raw or data.get("powerDTOs")),
        hr_zones_total_seconds=(zone_total := round(sum(hr_zones.values()), 2)) or None,
        activity_duration_seconds=summary.duration_seconds,
        hr_zone_coverage_percent=(
            round(zone_total / summary.duration_seconds * 100, 1)
            if zone_total and summary.duration_seconds
            else None
        ),
        hr_zone_floors_bpm=_zone_floors(hr_zones_raw),
    )


def _find_value(raw: Any, keys: tuple[str, ...]) -> Any:
    """Find a known scalar key in nested mappings without retaining unknown content."""
    if isinstance(raw, Mapping):
        for key in keys:
            if raw.get(key) is not None:
                return raw[key]
        for value in raw.values():
            found = _find_value(value, keys)
            if found is not None:
                return found
    elif isinstance(raw, list | tuple):
        for value in raw:
            found = _find_value(value, keys)
            if found is not None:
                return found
    return None


# Keys through which Garmin has been observed to ship the human-readable status wording.
STATUS_PHRASE_KEYS = (
    "trainingStatusFeedbackPhrase",
    "trainingStatusPhrase",
    "trainingStatusKey",
)


def _status_phrase(status_raw: Any) -> str | None:
    """Return Garmin's training-status wording, never its opaque numeric code.

    ``trainingStatus`` is a code in current responses.  Rendering it as text would make a
    meaningless number look like a Garmin status name, and garmin-owl does not ship a
    code-to-label table it cannot verify against the installed client, so a bare code yields
    no label at all -- it is reported separately as ``training_status_code``.
    """
    phrase = _find_value(status_raw, STATUS_PHRASE_KEYS)
    if isinstance(phrase, str) and not phrase.strip().isdigit():
        return _text(phrase)
    value = _find_value(status_raw, ("trainingStatus",))
    # A numeric string such as "7" is a code wearing a string's clothes, not a label.
    if isinstance(value, str) and not value.strip().isdigit():
        return _text(value)
    return None


def _status_code(status_raw: Any) -> int | None:
    """Return Garmin's numeric training-status code, whatever type it arrives as."""
    value = _find_value(status_raw, ("trainingStatus",))
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return _integer(value)
    if isinstance(value, str) and value.strip().isdigit():
        return _integer(value.strip())
    return None


def normalize_training_load(
    status_raw: Any,
    max_metrics_raw: Any,
    endurance_raw: Any,
    hill_raw: Any,
    date: str,
    unavailable_sources: Sequence[str] = (),
) -> TrainingLoad:
    """Extract only the documented/observed aggregate training fields."""
    phrase = _status_phrase(status_raw)
    code = _status_code(status_raw)
    unlabeled_code = [] if phrase is not None or code is None else [unlabeled_status_notice(code)]
    return TrainingLoad(
        date=date,
        training_status=phrase,
        training_status_code=code,
        # ``monthlyLoad`` is deliberately not accepted here: it is a different Garmin metric on a
        # different window, and substituting it would silently mislabel the acute load.
        acute_load=_rounded(
            _find_value(
                status_raw,
                ("dailyTrainingLoadAcute", "acuteTrainingLoad", "acuteLoad"),
            ),
            1,
        ),
        load_ratio=_rounded(
            _find_value(
                status_raw,
                ("dailyAcuteChronicWorkloadRatio", "acuteChronicWorkloadRatio", "loadRatio"),
            ),
            2,
        ),
        vo2_max=_rounded(
            _find_value(max_metrics_raw, ("vo2MaxPreciseValue", "vo2MaxValue", "vo2Max")), 1
        ),
        endurance_score=_rounded(_find_value(endurance_raw, ("overallScore", "enduranceScore")), 1),
        hill_score=_rounded(_find_value(hill_raw, ("overallScore", "hillScore")), 1),
        chronic_load=_rounded(_find_value(status_raw, ("dailyTrainingLoadChronic",)), 1),
        acwr_percent=_rounded(_find_value(status_raw, ("acwrPercent",)), 1),
        acwr_status=_text(_find_value(status_raw, ("acwrStatus",))),
        acwr_feedback=_text(_find_value(status_raw, ("acwrStatusFeedback",))),
        optimal_load_min=_rounded(_find_value(status_raw, ("loadTunnelMin",)), 1),
        optimal_load_max=_rounded(_find_value(status_raw, ("loadTunnelMax",)), 1),
        weekly_load=_rounded(_find_value(status_raw, ("weeklyTrainingLoad",)), 1),
        low_aerobic_load=_rounded(_find_value(status_raw, ("monthlyLoadAerobicLow",)), 1),
        low_aerobic_target_min=_rounded(
            _find_value(status_raw, ("monthlyLoadAerobicLowTargetMin",)), 1
        ),
        low_aerobic_target_max=_rounded(
            _find_value(status_raw, ("monthlyLoadAerobicLowTargetMax",)), 1
        ),
        high_aerobic_load=_rounded(_find_value(status_raw, ("monthlyLoadAerobicHigh",)), 1),
        high_aerobic_target_min=_rounded(
            _find_value(status_raw, ("monthlyLoadAerobicHighTargetMin",)), 1
        ),
        high_aerobic_target_max=_rounded(
            _find_value(status_raw, ("monthlyLoadAerobicHighTargetMax",)), 1
        ),
        anaerobic_load=_rounded(_find_value(status_raw, ("monthlyLoadAnaerobic",)), 1),
        anaerobic_target_min=_rounded(
            _find_value(status_raw, ("monthlyLoadAnaerobicTargetMin",)), 1
        ),
        anaerobic_target_max=_rounded(
            _find_value(status_raw, ("monthlyLoadAnaerobicTargetMax",)), 1
        ),
        load_focus_feedback=_text(_find_value(status_raw, ("trainingBalanceFeedbackPhrase",))),
        heat_acclimation_percent=_rounded(
            _find_value(status_raw, ("heatAcclimationPercentage", "heatAcclimationPercent")), 1
        ),
        altitude_acclimation_percent=_rounded(
            _find_value(
                status_raw,
                (
                    "altitudeAcclimationPercentage",
                    "altitudeAcclimationPercent",
                    "altitudeAcclimation",
                ),
            ),
            1,
        ),
        availability=[
            *unlabeled_code,
            *(unavailable_source_notice(source) for source in unavailable_sources),
        ],
    )


def normalize_training_zones(hr_raw: Any, power_raw: Any) -> TrainingZones:
    """Normalize only profile thresholds; percentages and inferred ceilings are excluded."""
    heart_rate: list[HeartRateZoneProfile] = []
    for item in _list(hr_raw):
        data = _map(item)
        floors = {
            f"zone_{zone}": value
            for zone in range(1, 6)
            if (value := _integer(data.get(f"zone{zone}Floor"))) is not None
        }
        heart_rate.append(
            HeartRateZoneProfile(
                sport=_text(data.get("sport")),
                training_method=_text(data.get("trainingMethod")),
                max_heart_rate_bpm=_integer(data.get("maxHeartRateUsed")),
                resting_heart_rate_bpm=_integer(data.get("restingHeartRateUsed")),
                lactate_threshold_heart_rate_bpm=_integer(
                    data.get("lactateThresholdHeartRateUsed")
                ),
                zone_floors_bpm=floors,
            )
        )
    power: list[PowerZoneProfile] = []
    for item in _list(power_raw):
        data = _map(item)
        floors = {
            f"zone_{zone}": value
            for zone in range(1, 8)
            if (value := _integer(data.get(f"zone{zone}Floor"))) is not None
        }
        power.append(
            PowerZoneProfile(
                sport=_text(data.get("sport")),
                functional_threshold_power_w=_integer(data.get("functionalThresholdPower")),
                zone_floors_w=floors,
            )
        )
    notices: list[AvailabilityNotice] = []
    for field, values in (("heart_rate", heart_rate), ("power", power)):
        if not values:
            notices.append(
                AvailabilityNotice(
                    field=field,
                    status=MISSING_OR_UNSUPPORTED,
                    message=f"Garmin returned no {field.replace('_', ' ')} zone profile.",
                )
            )
    return TrainingZones(heart_rate=heart_rate, power=power, availability=notices)


def normalize_running_tolerance(raw: Any, start_date: str, end_date: str) -> RunningTolerance:
    points: list[RunningTolerancePoint] = []
    for item in _list(raw):
        data = _map(item)
        cdate = _text(data.get("calendarDate"))
        if cdate is None or not start_date <= cdate <= end_date:
            continue
        points.append(
            RunningTolerancePoint(
                date=cdate,
                acute_distance_m=_rounded(data.get("acuteDistance"), 1),
                acute_impact_load=_rounded(data.get("acuteImpactLoad"), 1),
                acute_tolerance=_rounded(data.get("acuteTolerance"), 1),
                feedback=_text(data.get("runningToleranceFeedBackPhrase")),
            )
        )
    return RunningTolerance(
        start_date=start_date,
        end_date=end_date,
        points=sorted(points, key=lambda point: point.date),
        availability=(
            []
            if points
            else [
                AvailabilityNotice(
                    field="running_tolerance",
                    status=MISSING_OR_UNSUPPORTED,
                    message="Garmin returned no running-tolerance data in this range.",
                )
            ]
        ),
    )


def normalize_sleep_range(raw: Any) -> dict[str, SleepSummary]:
    """Normalize Garmin's compact sleep history without pretending it is a full sleep read."""
    result: dict[str, SleepSummary] = {}
    for item in _list(raw):
        root = _map(item)
        cdate = _text(root.get("calendarDate"))
        data = _map(root.get("values"))
        if cdate is None:
            continue
        result[cdate] = SleepSummary(
            date=cdate,
            sleep_score=_integer(data.get("sleepScore")),
            total_sleep_seconds=_integer(data.get("totalSleepTimeInSeconds")),
            deep_sleep_seconds=_integer(data.get("deepTime")),
            light_sleep_seconds=_integer(data.get("lightTime")),
            rem_sleep_seconds=_integer(data.get("remTime")),
            awake_seconds=_integer(data.get("awakeTime")),
            average_respiration=_rounded(data.get("respiration"), 1),
            average_spo2_percent=_rounded(data.get("spO2"), 1),
            average_hr_bpm=_rounded(data.get("avgHeartRate"), 1),
            sleep_need_minutes=_integer(data.get("sleepNeed")),
            sleep_alignment_status=_text(data.get("sleepAlignmentStatus")),
            # Verified against avgSkinTempDeviationC from the single-night response.
            skin_temperature_deviation_c=_rounded(data.get("skinTempC"), 2),
            skin_temperature_basis=(
                SKIN_TEMPERATURE_BASIS if data.get("skinTempC") is not None else None
            ),
            body_battery_change=_integer(data.get("bodyBatteryChange")),
        )
    return result


def normalize_hrv_range(raw: Any) -> dict[str, HrvSummary]:
    root = _map(raw)
    entries = _list(root.get("hrvSummaries")) if root else _list(raw)
    result: dict[str, HrvSummary] = {}
    for item in entries:
        data = _map(item)
        cdate = _text(data.get("calendarDate"))
        if cdate is not None:
            result[cdate] = normalize_hrv(data, cdate)
    return result


def normalize_daily_summary_range(raw: Any) -> dict[str, DailySummary]:
    """The whole-day metrics garmin-owl reads from Garmin's range summaries, per day.

    The range read nests its fields differently from the single-day summary and has no Body
    Battery at wake. Verified live over a year: these four match the single-metric reads exactly.
    """
    result: dict[str, DailySummary] = {}
    for item in _list(_map(raw).get("data")):
        data = _map(item)
        cdate = _text(data.get("calendarDate"))
        if cdate is None:
            continue
        stress = _integer(_map(data.get("stress")).get("avgLevel"))
        battery = _map(data.get("bodyBattery"))
        result[cdate] = DailySummary(
            date=cdate,
            resting_hr_bpm=_integer(_map(data.get("heartRate")).get("restingValue")),
            # Garmin uses negative levels for "not enough data", never as a measurement.
            average_stress=stress if stress is not None and stress >= 0 else None,
            body_battery_charged=_integer(battery.get("chargedValue")),
            body_battery_drained=_integer(battery.get("drainedValue")),
        )
    return result


def normalize_vo2max_range(raw: Any) -> dict[str, dict[str, float | None]]:
    """Garmin's max-metrics history: VO2 max per sport family and fitness age, per day.

    ``generic`` is Garmin's running/walking estimate (the payload does not say which of the
    two) and ``cycling`` its cycling estimate. Days without an update are absent.
    """
    result: dict[str, dict[str, float | None]] = {}
    for item in _list(raw):
        root = _map(item)
        for sport in ("generic", "cycling"):
            entry = _map(root.get(sport))
            cdate = _text(entry.get("calendarDate"))
            value = _rounded(_first(entry, "vo2MaxPreciseValue", "vo2MaxValue"), 1)
            if cdate is None or value is None or value <= 0:
                continue
            day = result.setdefault(cdate[:10], {})
            day[f"vo2max_{sport}"] = value
            if sport == "generic":
                day["fitness_age"] = _rounded(entry.get("fitnessAge"), 1)
    return result


_CYCLE_PHASES = {
    1: "menstruation",
    2: "follicular",
    3: "ovulation",
    4: "luteal",
}


def normalize_cycle(raw_day: Any, raw_calendar: Any, date: str) -> CycleSummary:
    """Normalize cycle timing only; intentionally exclude logs, notes, and symptoms."""
    day_root = _map(raw_day)
    summary = _map(day_root.get("daySummary"))
    phase_code = _integer(summary.get("currentPhase"))
    start_text = _text(summary.get("startDate"))
    fertile_start: str | None = None
    fertile_end: str | None = None
    start_offset = _integer(summary.get("fertileWindowStart"))
    window_length = _integer(summary.get("lengthOfFertileWindow"))
    if start_text and start_offset and start_offset > 0:
        try:
            start = date_value.fromisoformat(start_text) + timedelta(days=start_offset - 1)
            fertile_start = start.isoformat()
            if window_length and window_length > 0:
                fertile_end = (start + timedelta(days=window_length - 1)).isoformat()
        except ValueError:
            pass

    calendar = _map(raw_calendar)
    predicted_dates: list[str] = []
    for item in _list(calendar.get("cycleSummaries")):
        cycle = _map(item)
        predicted = cycle.get("predictedCycle") is True
        predicted_start = _text(cycle.get("startDate"))
        if predicted and predicted_start and predicted_start >= date:
            predicted_dates.append(predicted_start)

    availability = cycle_derived_notices(fertile_start, fertile_end)
    if not summary:
        availability.append(cycle_notices("unsupported_or_not_configured", date)[0])
    return CycleSummary(
        date=date,
        phase=_CYCLE_PHASES.get(phase_code) if phase_code is not None else None,
        phase_code=phase_code,
        day_in_cycle=_integer(summary.get("dayInCycle")),
        cycle_start_date=start_text,
        period_length_days=_integer(summary.get("periodLength")),
        cycle_type=_text(summary.get("cycleType")),
        days_until_next_phase=_integer(summary.get("daysUntilNextPhase")),
        predicted_cycle_length_days=_integer(summary.get("predictedCycleLength")),
        fertile_window_start=fertile_start,
        fertile_window_end=fertile_end,
        next_predicted_cycle_start=min(predicted_dates, default=None),
        availability=availability,
    )


def _weigh_in_timestamp(data: Mapping[str, Any]) -> str | None:
    """Return an ISO timestamp with offset whose first ten characters are the weigh-in's date.

    Garmin's weight range read reports ``date`` as epoch milliseconds of local wall time and
    ``timestampGMT`` as the true instant. The date prefix is what the cache filters on.
    """
    local = _first(data, "timestampLocal", "date")
    rendered = local_iso(data.get("timestampGMT"), local)
    if rendered is not None:
        return rendered
    return _text(_first(data, "calendarDate", "summaryDate"))


def _weigh_ins(items: Any) -> list[Mapping[str, Any]]:
    """Flatten ``dailyWeightSummaries`` entries, which nest each weigh-in under the day."""
    result: list[Mapping[str, Any]] = []
    for item in _list(items):
        data = _map(item)
        nested = _list(data.get("allWeightMetrics")) or (
            [data["latestWeight"]] if isinstance(data.get("latestWeight"), Mapping) else []
        )
        if nested:
            result.extend(_map(entry) for entry in nested)
        else:
            result.append(data)
    return result


def normalize_body_composition(raw: Any) -> list[BodyCompositionEntry]:
    root = _map(raw)
    items = _first(root, "dateWeightList", "dailyWeightSummaries", "weightList")
    if items is None and isinstance(raw, list):
        items = raw
    result: list[BodyCompositionEntry] = []
    for data in _weigh_ins(items):
        weight = _number(_first(data, "weight", "weightInGrams", "weightValue"))
        if weight is not None and weight > 500:
            weight /= 1000
        muscle = _number(_first(data, "muscleMass", "muscleMassInGrams"))
        if muscle is not None and muscle > 500:
            muscle /= 1000
        bone = _number(_first(data, "boneMass", "boneMassInGrams"))
        if bone is not None and bone > 100:
            bone /= 1000
        result.append(
            BodyCompositionEntry(
                timestamp=_weigh_in_timestamp(data),
                weight_kg=weight,
                bmi=_number(data.get("bmi")),
                body_fat_percent=_number(_first(data, "bodyFat", "bodyFatPercent")),
                body_water_percent=_number(_first(data, "bodyWater", "bodyWaterPercent")),
                muscle_mass_kg=muscle,
                bone_mass_kg=bone,
                visceral_fat_rating=_number(_first(data, "visceralFat", "visceralFatRating")),
            )
        )
    return result
