"""Validated MCP-facing application service, independent of transport."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable, Sequence
from datetime import date, timedelta
from functools import wraps
from pathlib import Path
from statistics import fmean
from typing import Any

from . import activity_series as samples
from .client import (
    GarminDataClient,
    GarminOwlAuthError,
    GarminOwlError,
    GarminOwlMissingDataError,
    GarminOwlRateLimitError,
    GarminOwlUnavailableError,
)
from .coverage import data_coverage
from .database import GarminDatabase, default_db_path
from .events import events_between
from .models import (
    ActivityComparison,
    ActivityDetail,
    ActivityDetailBatch,
    ActivityFailure,
    ActivityList,
    ActivitySegment,
    ActivitySegments,
    ActivitySummary,
    ActivityTimeseries,
    AvailabilityNotice,
    BodyBatterySummary,
    BodyCompositionList,
    ComparisonDelta,
    DailyRecoveryPoint,
    DailySeries,
    DailySummary,
    HrvSummary,
    PeriodSummary,
    RecoverySummary,
    RecoveryTrend,
    SegmentComparison,
    SegmentMatch,
    SleepSummary,
    StressSummary,
    TrainingContext,
    TrainingLoad,
    TrainingReadiness,
    TrainingWeek,
    TrendMetric,
    UnmatchedActivity,
    Vo2MaxHistory,
)
from .normalize import (
    hours_from_minutes,
    local_iso,
    normalize_activities,
    normalize_activity_detail,
    normalize_body_battery,
    normalize_body_battery_range,
    normalize_body_composition,
    normalize_cycle,
    normalize_daily_summary,
    normalize_hrv,
    normalize_hrv_range,
    normalize_resting_hr_range,
    normalize_running_tolerance,
    normalize_sleep,
    normalize_sleep_range,
    normalize_stress,
    normalize_training_load,
    normalize_training_readiness,
    normalize_training_zones,
)
from .notes import ActivityNotes, NoteMode
from .notices import (
    MISSING_OR_UNSUPPORTED,
    NOT_RECORDED,
    RATE_LIMITED,
    RETRIEVAL_FAILED,
    derived_notice,
    partial_coverage_notice,
    zone_notice,
)
from .series import SeriesReader, validate_metrics
from .symptoms import MAX_LOG_DAYS, Symptoms
from .sync import SyncEngine, dates_between, read_training_load_sources

_DATE_FORMAT = re.compile(r"\d{4}-\d{2}-\d{2}")
# Keys that identify or qualify a day rather than carry a Garmin measurement.
_NOT_METRICS = frozenset({"date", "availability", "skin_temperature_basis"})
MAX_RANGE_DAYS = 366
MAX_ACTIVITIES = 100
MAX_ACTIVITY_OFFSET = 10_000
# Character budget for one activity page as the client receives it (compact JSON). A page of
# 100 full listings reached 60-68k characters and overflowed client tool-output limits.
ACTIVITY_LIST_CHAR_BUDGET = 40_000
MAX_BATCH_ACTIVITIES = 50
DETAIL_BATCH_CHAR_BUDGET = 40_000
# Room kept for the envelope and the not_returned entries of up to 50 IDs.
_DETAIL_ENVELOPE_RESERVE = 4_000
COMPACT_DETAIL_FIELDS = (
    "activity_id",
    "name",
    "start_time",
    "activity_type",
    "duration_seconds",
    "distance_m",
    "calories_kcal",
    "average_hr_bpm",
    "max_hr_bpm",
    "recovery_hr_bpm",
    "estimated_sweat_loss_ml",
    "activity_training_load",
    "vo2_max",
    "description",
    "perceived_effort",
    "feel",
)
COMPACT_ACTIVITY_FIELDS = (
    "activity_id",
    "name",
    "start_time",
    "activity_type",
    "duration_seconds",
    "distance_m",
    "calories_kcal",
    "average_hr_bpm",
    "max_hr_bpm",
    "activity_training_load",
    "aerobic_training_effect",
    "anaerobic_training_effect",
    "vo2_max",
    "recovery_hr_bpm",
    "estimated_sweat_loss_ml",
    "has_description",
)
MAX_TREND_DAYS = 28
MAX_SUMMARY_DAYS = 1096
MAX_WEEKLY_SUMMARY_DAYS = 366
DEFAULT_SERIES_DAYS = 90
DEFAULT_SUMMARY_DAYS = 365
SERIES_OUTPUTS = ("inline", "csv", "json")
DEFAULT_RANGE_DAYS = 30
# Window used when get_activities is called without any date, so the cached and uncached paths
# answer the same question instead of silently differing.
DEFAULT_ACTIVITY_DAYS = 14
# On-demand per-activity sample analysis.
MAX_RESAMPLE_SECONDS = 600
MIN_CLIMB_RANGE_M = (1.0, 200.0)
MAX_COMPARED_ACTIVITIES = 10
SEGMENT_SELECTORS = ("largest_climb", "distance_window")

_FAILURE_STATUS: dict[type[GarminOwlError], str] = {
    GarminOwlMissingDataError: MISSING_OR_UNSUPPORTED,
    GarminOwlRateLimitError: RATE_LIMITED,
    GarminOwlUnavailableError: RETRIEVAL_FAILED,
}
_FAILURE_MESSAGE = {
    MISSING_OR_UNSUPPORTED: "Garmin returned no data for this metric on this date.",
    RATE_LIMITED: "Garmin rate-limited this read; the value was not retrieved, not absent.",
    RETRIEVAL_FAILED: "This Garmin read failed; the value was not retrieved, not absent.",
}


def _with_events(
    result: DailySeries | PeriodSummary | Vo2MaxHistory, start: date, end: date
) -> dict[str, Any]:
    """Attach the user's own annotations overlapping the range, read from the local file."""
    events, notices = events_between(start, end)
    result.events = events or None
    result.availability.extend(notices)
    return result.compact()


def _compact_listing(item: ActivitySummary) -> ActivitySummary:
    listing = item.listing()
    return ActivitySummary(**{field: getattr(listing, field) for field in COMPACT_ACTIVITY_FIELDS})


class GarminOwlInputError(ValueError):
    """A fixed, user-correctable validation message safe to expose over MCP."""


def parse_date(value: str | None, *, default: date | None = None, name: str = "date") -> date:
    if value is None:
        return default or date.today()
    shown = repr(value[:20]) if isinstance(value, str) else type(value).__name__
    if not isinstance(value, str) or not _DATE_FORMAT.fullmatch(value):
        raise GarminOwlInputError(f"{name} {shown} must use YYYY-MM-DD format, e.g. 2026-10-09")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise GarminOwlInputError(f"{name} {shown} is not a real calendar date") from None


def _disclosing_missing(
    field: str, label: str
) -> Callable[[Callable[..., dict[str, Any]]], Callable[..., dict[str, Any]]]:
    """Say so when Garmin returned no values for a day, instead of answering with a bare date."""

    def decorator(read: Callable[..., dict[str, Any]]) -> Callable[..., dict[str, Any]]:
        @wraps(read)
        def wrapper(*args: Any, **kwargs: Any) -> dict[str, Any]:
            data = read(*args, **kwargs)
            if data.get("availability") or any(key not in _NOT_METRICS for key in data):
                return data
            notice = AvailabilityNotice(
                field=field,
                status=MISSING_OR_UNSUPPORTED,
                message=(
                    f"Garmin returned no {label} for {data['date']}: the device may not have "
                    "been worn, synced yet, or support it. Nothing was estimated."
                ),
            )
            return {**data, "availability": [notice.compact()]}

        return wrapper

    return decorator


def parse_range(
    start_date: str | None,
    end_date: str | None,
    *,
    default_days: int = DEFAULT_RANGE_DAYS,
    max_days: int = MAX_RANGE_DAYS,
) -> tuple[str, str]:
    today = date.today()
    end = parse_date(end_date, default=today, name="end_date")
    start = parse_date(
        start_date, default=end - timedelta(days=default_days - 1), name="start_date"
    )
    if start > end:
        raise GarminOwlInputError("start_date must be on or before end_date")
    if (end - start).days + 1 > max_days:
        raise GarminOwlInputError(f"date range cannot exceed {max_days} days")
    return start.isoformat(), end.isoformat()


def validate_activity_id(activity_id: int) -> int:
    if isinstance(activity_id, bool) or activity_id <= 0:
        raise GarminOwlInputError("activity_id must be a positive integer")
    return activity_id


def _zone_availability(
    hr_zones: Any, power_zones: Any, power_read: bool = True
) -> list[AvailabilityNotice]:
    notices = []
    if hr_zones is None:
        notices.append(zone_notice("hr_zones_seconds", "unsupported_or_unavailable"))
    if not power_read:
        notices.append(zone_notice("power_zones_seconds", NOT_RECORDED))
    elif power_zones is None:
        notices.append(zone_notice("power_zones_seconds", "unsupported_or_unavailable"))
    return notices


def _sum_present(values: Iterable[float | None], *, digits: int = 2) -> tuple[float | None, int]:
    """Sum only the values Garmin actually reported, and count them.

    Returns ``None`` rather than ``0`` when nothing reported the metric, so that "no activity
    recorded distance" stays distinguishable from "the activities covered zero distance".
    """
    present = [value for value in values if value is not None]
    return (round(sum(present), digits) if present else None, len(present))


class GarminTools:
    def __init__(
        self,
        client: GarminDataClient | None = None,
        database: GarminDatabase | None = None,
    ) -> None:
        self.client = client or GarminDataClient()
        # Explicitly injected clients are normally unit-test fakes. Caching is opt-in there;
        # production construction always uses the local normalized database.
        self.database = (
            database if database is not None else (GarminDatabase() if client is None else None)
        )
        self.sync = SyncEngine(self.client, self.database) if self.database is not None else None

        self.notes = ActivityNotes(self.client, self.database)
        self.symptoms = Symptoms(self.client)

    # Symptom entries can be edited for any day at any time, so they are never cached.
    def get_symptom_items(self) -> dict[str, Any]:
        return self.symptoms.items()

    def get_symptom_log(
        self, start_date: str | None = None, end_date: str | None = None
    ) -> dict[str, Any]:
        start, end = parse_range(
            start_date, end_date, default_days=14, max_days=MAX_LOG_DAYS
        )
        return self.symptoms.log(start, end)

    def preview_symptom_item(self, name: str, takes_amount: bool = False) -> dict[str, Any]:
        return self.symptoms.preview_item(name, takes_amount)

    def commit_symptom_item(
        self, name: str, confirmation_token: str, takes_amount: bool = False
    ) -> dict[str, Any]:
        return self.symptoms.commit_item(name, takes_amount, confirmation_token)

    def preview_symptom_entry(
        self,
        item_id: int,
        date: str | None = None,
        present: bool = True,
        amount: int | None = None,
    ) -> dict[str, Any]:
        return self.symptoms.preview_entry(
            item_id, parse_date(date).isoformat(), present, amount
        )

    def commit_symptom_entry(
        self,
        item_id: int,
        date: str,
        confirmation_token: str,
        present: bool = True,
        amount: int | None = None,
    ) -> dict[str, Any]:
        return self.symptoms.commit_entry(
            item_id, parse_date(date).isoformat(), present, amount, confirmation_token
        )

    def preview_activity_note(
        self, activity_id: int, text: str, mode: NoteMode = "append"
    ) -> dict[str, Any]:
        return self.notes.preview(activity_id, text, mode)

    def commit_activity_note(
        self,
        activity_id: int,
        text: str,
        confirmation_token: str,
        mode: NoteMode = "append",
    ) -> dict[str, Any]:
        return self.notes.commit(activity_id, text, confirmation_token, mode)

    @property
    def export_dir(self) -> Path:
        """garmin-owl's own export folder, next to the local cache."""
        base = self.database.path.parent if self.database is not None else default_db_path().parent
        return base / "exports"

    def _series_reader(self) -> SeriesReader:
        if self.database is None or self.sync is None:
            raise RuntimeError("daily series require the local normalized cache")
        return SeriesReader(self.client, self.database, self.sync)

    @staticmethod
    def _past_range(
        start_date: str | None, end_date: str | None, *, default_days: int, max_days: int
    ) -> tuple[date, date]:
        start, end = parse_range(start_date, end_date, default_days=default_days, max_days=max_days)
        if date.fromisoformat(end) > date.today():
            raise GarminOwlInputError("end_date cannot be in the future")
        return date.fromisoformat(start), date.fromisoformat(end)

    def get_daily_series(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
        metrics: Sequence[str] | None = None,
        output: str = "inline",
    ) -> dict[str, Any]:
        if output not in SERIES_OUTPUTS:
            raise GarminOwlInputError(f"output must be one of: {', '.join(SERIES_OUTPUTS)}")
        chosen = validate_metrics(metrics, error=GarminOwlInputError)
        start, end = self._past_range(
            start_date, end_date, default_days=DEFAULT_SERIES_DAYS, max_days=MAX_RANGE_DAYS
        )
        return _with_events(
            self._series_reader().daily_series(
                start, end, chosen, output=output, export_dir=self.export_dir
            ),
            start,
            end,
        )

    def get_period_summary(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
        group_by: str = "month",
        metrics: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        if group_by not in ("month", "week"):
            raise GarminOwlInputError("group_by must be 'month' or 'week'")
        chosen = validate_metrics(metrics, error=GarminOwlInputError)
        start, end = self._past_range(
            start_date,
            end_date,
            default_days=DEFAULT_SUMMARY_DAYS,
            max_days=MAX_SUMMARY_DAYS if group_by == "month" else MAX_WEEKLY_SUMMARY_DAYS,
        )
        return _with_events(
            self._series_reader().period_summary(start, end, chosen, group_by), start, end
        )

    def get_vo2max_history(
        self, start_date: str | None = None, end_date: str | None = None
    ) -> dict[str, Any]:
        start, end = self._past_range(
            start_date, end_date, default_days=DEFAULT_SUMMARY_DAYS, max_days=MAX_SUMMARY_DAYS
        )
        return _with_events(self._series_reader().vo2max_history(start, end), start, end)

    def get_data_coverage(self, refresh: bool = False) -> dict[str, Any]:
        return data_coverage(self.client, self.database, refresh=refresh)

    def _ensure(self, resource: str, cdate: str) -> None:
        if self.sync is not None:
            self.sync.ensure_resource(resource, cdate)

    def get_daily_summary(self, date: str | None = None) -> dict[str, Any]:
        cdate = parse_date(date).isoformat()
        if self.database is not None:
            self._ensure("daily", cdate)
            cached = self.database.get_daily(cdate)
            if cached is not None:
                return cached.compact()
        return normalize_daily_summary(self.client.daily_summary(cdate), cdate).compact()

    @_disclosing_missing("sleep", "sleep data")
    def get_sleep(self, date: str | None = None) -> dict[str, Any]:
        cdate = parse_date(date).isoformat()
        if self.database is not None:
            self._ensure("sleep", cdate)
            cached = self.database.get_sleep(cdate)
            if cached is not None:
                return cached.compact()
        return normalize_sleep(self.client.sleep(cdate), cdate).compact()

    @_disclosing_missing("hrv", "HRV data")
    def get_hrv(self, date: str | None = None, include_timeseries: bool = False) -> dict[str, Any]:
        cdate = parse_date(date).isoformat()
        if self.database is not None and not include_timeseries:
            self._ensure("hrv", cdate)
            cached = self.database.get_hrv(cdate)
            if cached is not None:
                return cached.compact()
        return normalize_hrv(
            self.client.hrv(cdate), cdate, include_timeseries=include_timeseries
        ).compact()

    @_disclosing_missing("training_readiness", "training readiness")
    def get_training_readiness(self, date: str | None = None) -> dict[str, Any]:
        cdate = parse_date(date).isoformat()
        if self.database is not None:
            self._ensure("readiness", cdate)
            cached = self.database.get_readiness(cdate)
            if cached is not None:
                return cached.compact()
        return normalize_training_readiness(self.client.training_readiness(cdate), cdate).compact()

    @_disclosing_missing("body_battery", "Body Battery data")
    def get_body_battery(
        self, date: str | None = None, include_timeseries: bool = False
    ) -> dict[str, Any]:
        """Answer from the Body Battery endpoint itself, cached under its own key.

        Serving this from the daily-summary row returned only charged/drained and silently
        dropped the start/end/highest/lowest levels the uncached path provides, so the same
        tool answered with a different shape depending on cache state.
        """
        cdate = parse_date(date).isoformat()
        if self.database is not None and not include_timeseries:
            if self.database.is_fresh("body_battery", cdate):
                cached = self.database.get_body_battery(cdate)
                if cached is not None:
                    return cached.compact()
        item = normalize_body_battery(
            self.client.body_battery(cdate), cdate, include_timeseries=include_timeseries
        )
        if self.database is not None:
            self.database.put_body_battery(item)
        return item.compact()

    @_disclosing_missing("stress", "stress data")
    def get_stress(
        self, date: str | None = None, include_timeseries: bool = False
    ) -> dict[str, Any]:
        """Answer from the stress endpoint itself, cached under its own key.

        The daily-summary row carries only the average and maximum, so serving this tool from
        it dropped every per-band duration that its description promises.
        """
        cdate = parse_date(date).isoformat()
        if self.database is not None and not include_timeseries:
            if self.database.is_fresh("stress", cdate):
                cached = self.database.get_stress(cdate)
                if cached is not None:
                    return cached.compact()
        item = normalize_stress(
            self.client.stress(cdate), cdate, include_timeseries=include_timeseries
        )
        if self.database is not None:
            self.database.put_stress(item)
        return item.compact()

    def _component[T](
        self, field: str, read: Callable[[], T], notices: list[AvailabilityNotice]
    ) -> T | None:
        """Run one component read, recording *why* it is absent instead of failing the whole.

        Authentication failure is re-raised: it makes every field unavailable, so reporting it
        as a per-metric gap would misrepresent the account state as missing device data.
        """
        try:
            return read()
        except GarminOwlAuthError:
            raise
        except GarminOwlError as exc:
            status = _FAILURE_STATUS.get(type(exc), RETRIEVAL_FAILED)
            notices.append(
                AvailabilityNotice(field=field, status=status, message=_FAILURE_MESSAGE[status])
            )
            return None

    def get_recovery(self, date: str | None = None) -> dict[str, Any]:
        cdate = parse_date(date).isoformat()
        notices: list[AvailabilityNotice] = []
        daily = self._component(
            "daily_summary", lambda: DailySummary(**self.get_daily_summary(cdate)), notices
        )
        # Each component stays separate and Garmin-sourced; no proprietary score is calculated.
        return RecoverySummary(
            date=cdate,
            sleep=self._component("sleep", lambda: SleepSummary(**self.get_sleep(cdate)), notices),
            hrv=self._component("hrv", lambda: HrvSummary(**self.get_hrv(cdate)), notices),
            body_battery=self._component(
                "body_battery",
                lambda: BodyBatterySummary(**self.get_body_battery(cdate)),
                notices,
            ),
            stress=self._component(
                "stress", lambda: StressSummary(**self.get_stress(cdate)), notices
            ),
            resting_hr_bpm=daily.resting_hr_bpm if daily is not None else None,
            training_readiness=self._component(
                "training_readiness",
                lambda: TrainingReadiness(**self.get_training_readiness(cdate)),
                notices,
            ),
            availability=notices,
        ).compact()

    def get_activities(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
        limit: int = 20,
        activity_types: Sequence[str] | None = None,
        min_duration_minutes: float | None = None,
        compact: bool = False,
        offset: int = 0,
        order: str = "desc",
    ) -> dict[str, Any]:
        if isinstance(limit, bool) or not 1 <= limit <= MAX_ACTIVITIES:
            raise GarminOwlInputError(f"limit must be between 1 and {MAX_ACTIVITIES}")
        if isinstance(offset, bool) or not 0 <= offset <= MAX_ACTIVITY_OFFSET:
            raise GarminOwlInputError(f"offset must be between 0 and {MAX_ACTIVITY_OFFSET}")
        if order not in ("desc", "asc"):
            raise GarminOwlInputError("order must be 'desc' (newest first) or 'asc'")
        if min_duration_minutes is not None and (
            isinstance(min_duration_minutes, bool) or not 0 < min_duration_minutes <= 1440
        ):
            raise GarminOwlInputError("min_duration_minutes must be above 0 and at most 1440")
        types: list[str] | None = None
        if activity_types is not None:
            types = [str(item).strip() for item in activity_types]
            if not 1 <= len(types) <= 20 or not all(types):
                raise GarminOwlInputError("activity_types must hold 1-20 non-blank type keys")
        if start_date is None and end_date is None:
            # Both paths answer the same bounded question. Previously the uncached path asked
            # Garmin for the N most recent activities of all time while the cached path silently
            # applied a 14-day window, so the same call meant two different things.
            today = date.today()
            start = (today - timedelta(days=DEFAULT_ACTIVITY_DAYS - 1)).isoformat()
            end = today.isoformat()
        else:
            start, end = parse_range(start_date, end_date)
        return self._activity_list(
            start,
            end,
            limit,
            activity_types=types,
            min_duration_minutes=min_duration_minutes,
            compact=compact,
            offset=offset,
            order=order,
            size_cap=True,
        )

    def _range_activities(self, start: str, end: str) -> list[ActivitySummary]:
        """Every activity in the range, newest first."""
        if self.database is not None and self.sync is not None:
            self.sync.ensure_activities(start, end)
            return self.database.list_activities(start, end, limit=None)
        return normalize_activities(self.client.activities(start, end))

    def _activity_list(
        self,
        start: str,
        end: str,
        limit: int,
        activity_type: str | None = None,
        *,
        activity_types: list[str] | None = None,
        min_duration_minutes: float | None = None,
        compact: bool = False,
        offset: int = 0,
        order: str = "desc",
        size_cap: bool = False,
    ) -> dict[str, Any]:
        """List activities, filtering before paging so other types never crowd out matches."""
        items = self._range_activities(start, end)
        wanted = {
            item.casefold()
            for item in (activity_types or ([activity_type] if activity_type else []))
        }
        if wanted:
            items = [item for item in items if (item.activity_type or "").casefold() in wanted]
        if min_duration_minutes is not None:
            # An activity without a reported duration cannot be shown to meet the minimum.
            items = [
                item
                for item in items
                if item.duration_seconds is not None
                and item.duration_seconds >= min_duration_minutes * 60
            ]
        if order == "asc":
            items = items[::-1]
        page = items[offset : offset + limit]
        listed = [_compact_listing(item) if compact else item.listing() for item in page]
        capped = False
        if size_cap:
            used = 0
            for index, item in enumerate(listed):
                used += len(json.dumps(item.compact(), ensure_ascii=False, separators=(",", ":")))
                if used > ACTIVITY_LIST_CHAR_BUDGET and index > 0:
                    listed, capped = listed[:index], True
                    break
        remaining = len(items) > offset + len(listed)
        return ActivityList(
            start_date=start,
            end_date=end,
            activity_type=activity_type,
            activity_types=activity_types,
            min_duration_minutes=min_duration_minutes,
            # Echo paging only when it differs from the default, keeping old responses unchanged.
            order=order if order != "desc" else None,
            offset=offset or None,
            limit=limit,
            count=len(listed),
            matched=len(items),
            truncated=remaining,
            next_offset=offset + len(listed) if remaining else None,
            size_capped=capped or None,
            activities=listed,
        ).compact()

    def get_activity(self, activity_id: int, refresh: bool = False) -> dict[str, Any]:
        validate_activity_id(activity_id)
        prior: ActivityDetail | None = None
        if self.database is not None:
            # A settled activity's detail is otherwise cached indefinitely; ``refresh`` lets the
            # caller pick up notes or edits made in Garmin Connect afterwards with one re-read.
            cached = (
                None if refresh else self.database.get_activity(activity_id, require_detail=True)
            )
            if cached is not None:
                return cached.compact()
            prior = self.database.get_activity(activity_id)
        summary = self.client.activity_summary(activity_id)
        # Garmin answers a power-zone read for an activity without power with nothing useful,
        # so it is skipped: a batch of class sessions then costs two reads each, not three.
        has_power = any(
            getattr(normalize_activity_detail(summary).summary, field) is not None
            for field in ("average_power_w", "max_power_w", "normalized_power_w")
        )
        hr_zones, power_zones = self.client.activity_zones(activity_id, power=has_power)
        laps = summary.get("lapDTOs") if isinstance(summary, dict) else None
        detail = normalize_activity_detail(summary, laps, hr_zones, power_zones)
        detail.availability.extend(_zone_availability(hr_zones, power_zones, has_power))
        if self.database is not None:
            if prior is not None:
                # Garmin's detail read omits these list-only metrics; keep the listed values.
                detail.summary = detail.summary.model_copy(
                    update={
                        field: getattr(prior.summary, field)
                        for field in ("average_cadence", "average_stride_length_m")
                        if getattr(detail.summary, field) is None
                    }
                )
            self.database.put_activity_detail(detail)
        return detail.compact()

    def get_activities_detail(
        self, activity_ids: Sequence[int], detail: str = "compact", refresh: bool = False
    ) -> dict[str, Any]:
        if detail not in ("compact", "full"):
            raise GarminOwlInputError("detail must be 'compact' or 'full'")
        if not 1 <= len(activity_ids) <= MAX_BATCH_ACTIVITIES:
            raise GarminOwlInputError(
                f"activity_ids must contain between 1 and {MAX_BATCH_ACTIVITIES} IDs"
            )
        if len(set(activity_ids)) != len(activity_ids):
            raise GarminOwlInputError("activity_ids must be unique")
        for activity_id in activity_ids:
            validate_activity_id(activity_id)
        details: list[ActivityDetail] = []
        failures: list[ActivityFailure] = []
        stopped: GarminOwlError | None = None
        used = 0
        for activity_id in activity_ids:
            if stopped is not None:
                status = _FAILURE_STATUS.get(type(stopped), RETRIEVAL_FAILED)
                failures.append(
                    ActivityFailure(
                        activity_id=activity_id,
                        status=status,
                        message=f"Not read: {stopped} Call again later with the remaining IDs.",
                    )
                )
                continue
            try:
                item = ActivityDetail(**self.get_activity(activity_id, refresh))
            except GarminOwlAuthError:
                raise
            except GarminOwlMissingDataError:
                failures.append(
                    ActivityFailure(
                        activity_id=activity_id,
                        status=MISSING_OR_UNSUPPORTED,
                        message="Garmin has no activity with this ID for this account.",
                    )
                )
                continue
            except GarminOwlError as exc:
                # A rate limit or outage would fail every remaining read too.
                stopped = exc
                failures.append(
                    ActivityFailure(
                        activity_id=activity_id,
                        status=_FAILURE_STATUS.get(type(exc), RETRIEVAL_FAILED),
                        message=f"{exc} Call again later with the remaining IDs.",
                    )
                )
                continue
            if detail == "compact":
                item = item.model_copy(
                    update={
                        "summary": ActivitySummary(
                            **{
                                field: getattr(item.summary, field)
                                for field in COMPACT_DETAIL_FIELDS
                            }
                        ),
                        "laps": [],
                        "power_zones_seconds": {},
                        "availability": [
                            notice
                            for notice in item.availability
                            if notice.field != "power_zones_seconds"
                        ],
                    }
                )
            size = len(json.dumps(item.compact(), ensure_ascii=False, separators=(",", ":")))
            if details and used + size > DETAIL_BATCH_CHAR_BUDGET - _DETAIL_ENVELOPE_RESERVE:
                # The detail is cached now, so asking again for it costs nothing.
                failures.append(
                    ActivityFailure(
                        activity_id=activity_id,
                        status="size_budget",
                        message="Cached; left out for size. Request it again.",
                    )
                )
                continue
            used += size
            details.append(item)
        result = ActivityDetailBatch(
            requested=len(activity_ids),
            returned=len(details),
            detail=detail,
            activities=details,
            not_returned=failures,
        ).compact()
        if detail == "compact":
            # Compact mode leaves laps and power zones out entirely; empty containers would
            # read as "Garmin recorded none".
            for activity in result["activities"]:
                for key in ("laps", "power_zones_seconds", "hr_zones_seconds"):
                    if not activity.get(key):
                        activity.pop(key, None)
        return result

    def get_body_composition(
        self, start_date: str | None = None, end_date: str | None = None
    ) -> dict[str, Any]:
        start, end = parse_range(start_date, end_date)
        if self.database is not None:
            if not self.database.is_range_fresh("body_composition", start, end):
                raw = self.client.body_composition(start, end)
                if not isinstance(raw, list) and not (
                    isinstance(raw, dict)
                    and any(
                        isinstance(raw.get(key), list)
                        for key in ("dateWeightList", "dailyWeightSummaries", "weightList")
                    )
                ):
                    raise GarminOwlInputError("Incomplete weigh-in response; cache was not changed")
                fetched_entries = normalize_body_composition(raw)
                if any(item.timestamp is None for item in fetched_entries):
                    raise GarminOwlInputError("Incomplete weigh-in response; cache was not changed")
                self.database.replace_body_composition(start, end, fetched_entries)
            entries = self.database.get_body_composition(start, end)
        else:
            entries = normalize_body_composition(self.client.body_composition(start, end))
        return BodyCompositionList(
            start_date=start, end_date=end, count=len(entries), entries=entries
        ).compact()

    def get_recent_activities(
        self,
        days: int = 14,
        activity_type: str | None = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        if isinstance(days, bool) or not 1 <= days <= 90:
            raise GarminOwlInputError("days must be between 1 and 90")
        if isinstance(limit, bool) or not 1 <= limit <= MAX_ACTIVITIES:
            raise GarminOwlInputError(f"limit must be between 1 and {MAX_ACTIVITIES}")
        if activity_type is not None and not activity_type.strip():
            raise GarminOwlInputError("activity_type cannot be blank")
        end = date.today()
        start = end - timedelta(days=days - 1)
        return self._activity_list(start.isoformat(), end.isoformat(), limit, activity_type)

    def get_training_load(self, date: str | None = None) -> dict[str, Any]:
        cdate = parse_date(date).isoformat()
        if self.database is None or self.sync is None:
            payloads, unavailable = read_training_load_sources(self.client, cdate)
            return normalize_training_load(*payloads, cdate, unavailable).compact()
        self.sync.ensure_training_load(cdate)
        item = self.database.get_training_load(cdate)
        return item.compact() if item is not None else {"date": cdate}

    def get_training_zones(self) -> dict[str, Any]:
        """Return Garmin's configured HR and power thresholds without inferred ceilings."""
        heart_rate, power = self.client.training_zones()
        return normalize_training_zones(heart_rate, power).compact()

    def get_running_tolerance(self, days: int = 28, end_date: str | None = None) -> dict[str, Any]:
        if isinstance(days, bool) or not 1 <= days <= 90:
            raise GarminOwlInputError("days must be between 1 and 90")
        end = parse_date(end_date)
        start = end - timedelta(days=days - 1)
        try:
            raw = self.client.running_tolerance(start.isoformat(), end.isoformat())
        except GarminOwlMissingDataError:
            raw = None
        return normalize_running_tolerance(
            raw,
            start.isoformat(),
            end.isoformat(),
        ).compact()

    def _recovery_trend(self, days: int, end: date) -> RecoveryTrend:
        if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= MAX_TREND_DAYS:
            raise GarminOwlInputError(f"days must be between 1 and {MAX_TREND_DAYS}")
        start = end - timedelta(days=days - 1)
        requested = dates_between(start, end)
        if self.database is None or self.sync is None:
            raise RuntimeError("recovery trends require the local normalized cache")
        rows = self.database.recovery_rows(start.isoformat(), end.isoformat())
        by_date = {str(row["date"]): dict(row) for row in rows}
        availability: list[AvailabilityNotice] = []

        def missing(field: str) -> bool:
            return any(by_date.get(cdate, {}).get(field) is None for cdate in requested)

        def range_read(field: str, read: Callable[[], Any]) -> Any:
            try:
                return read()
            except GarminOwlMissingDataError:
                availability.append(
                    AvailabilityNotice(
                        field=field,
                        status=MISSING_OR_UNSUPPORTED,
                        message=f"Garmin returned no {field.replace('_', ' ')} range data.",
                    )
                )
                return None

        if missing("sleep_score") or missing("skin_temperature_deviation_c"):
            sleep_days = normalize_sleep_range(
                range_read(
                    "sleep",
                    lambda: self.client.sleep_range(start.isoformat(), end.isoformat()),
                )
            )
            for cdate, sleep in sleep_days.items():
                row = by_date.setdefault(cdate, {"date": cdate})
                for field, value in (
                    ("sleep_score", sleep.sleep_score),
                    ("average_hr_bpm", sleep.average_hr_bpm),
                    ("skin_temperature_deviation_c", sleep.skin_temperature_deviation_c),
                    ("body_battery_change", sleep.body_battery_change),
                ):
                    if row.get(field) is None:
                        row[field] = value
        if missing("nightly_avg_ms") and missing("last_night_avg_ms"):
            hrv_days = normalize_hrv_range(
                range_read(
                    "hrv",
                    lambda: self.client.hrv_range(start.isoformat(), end.isoformat()),
                )
            )
            for cdate, hrv in hrv_days.items():
                row = by_date.setdefault(cdate, {"date": cdate})
                for field, value in (
                    ("nightly_avg_ms", hrv.nightly_average_ms),
                    ("last_night_avg_ms", hrv.last_night_average_ms),
                    ("weekly_avg_ms", hrv.weekly_average_ms),
                ):
                    if row.get(field) is None:
                        row[field] = value
        if missing("resting_hr_bpm"):
            resting_days = normalize_resting_hr_range(
                range_read(
                    "resting_hr",
                    lambda: self.client.resting_hr_range(start.isoformat(), end.isoformat()),
                )
            )
            for cdate, value in resting_days.items():
                by_date.setdefault(cdate, {"date": cdate}).setdefault("resting_hr_bpm", value)
        if missing("body_battery_charged") or missing("body_battery_drained"):
            battery_days = normalize_body_battery_range(
                range_read(
                    "body_battery",
                    lambda: self.client.body_battery_range(start.isoformat(), end.isoformat()),
                )
            )
            for cdate, battery in battery_days.items():
                row = by_date.setdefault(cdate, {"date": cdate})
                if row.get("body_battery_charged") is None:
                    row["body_battery_charged"] = battery.charged
                if row.get("body_battery_drained") is None:
                    row["body_battery_drained"] = battery.drained
        unread_readiness: list[str] = []
        readiness_failure: GarminOwlError | None = None
        for cdate in requested:
            row = by_date.setdefault(cdate, {"date": cdate})
            if row.get("training_readiness") is not None:
                continue
            if readiness_failure is not None:
                unread_readiness.append(cdate)
                continue
            # Go through the cache so each day is read from Garmin once, not on every trend
            # request; days whose readiness is already fresh (even if empty) cost nothing.
            try:
                if not self.sync.ensure_resource("readiness", cdate):
                    continue
            except GarminOwlMissingDataError:
                continue
            except (GarminOwlRateLimitError, GarminOwlUnavailableError) as exc:
                # Readiness has no range read, so a long first window makes one read per day.
                # Stop at the first rate limit or outage instead of discarding every other
                # metric; days read so far stay cached, so asking again later continues here.
                readiness_failure = exc
                unread_readiness.append(cdate)
                continue
            readiness = self.database.get_readiness(cdate)
            if readiness is not None:
                row["training_readiness"] = readiness.score
                row["recovery_time_hours"] = readiness.recovery_time_hours
        if readiness_failure is not None:
            status = _FAILURE_STATUS.get(type(readiness_failure), RETRIEVAL_FAILED)
            availability.append(
                AvailabilityNotice(
                    field="training_readiness",
                    status=status,
                    message=(
                        f"Training readiness was not retrieved for {len(unread_readiness)} "
                        f"day(s) from {unread_readiness[0]} to {unread_readiness[-1]}: "
                        f"{readiness_failure} Those values are unknown, not absent."
                    ),
                )
            )
        point_fields = (
            "sleep_score",
            "nightly_avg_ms",
            "last_night_avg_ms",
            "weekly_avg_ms",
            "resting_hr_bpm",
            "training_readiness",
            "body_battery_charged",
            "body_battery_drained",
            "body_battery_change",
            "average_hr_bpm",
            "skin_temperature_deviation_c",
        )

        def has_data(cdate: str) -> bool:
            row = by_date.get(cdate, {})
            return any(row.get(field) is not None for field in point_fields)

        # The installed python-garminconnect models hrvSummary with weeklyAvg and lastNightAvg
        # and no nightlyAverage, so nightly_avg_ms is null for current accounts. Fall back to
        # Garmin's lastNightAvg -- the same per-night average under the key Garmin actually
        # sends -- and record below which source each point came from.
        fallback_dates = [
            cdate
            for cdate in requested
            if has_data(cdate)
            and by_date[cdate].get("nightly_avg_ms") is None
            and by_date[cdate].get("last_night_avg_ms") is not None
        ]
        points = [
            DailyRecoveryPoint(
                date=cdate,
                sleep_score=by_date[cdate].get("sleep_score"),
                hrv_nightly_average_ms=(
                    by_date[cdate].get("nightly_avg_ms")
                    if by_date[cdate].get("nightly_avg_ms") is not None
                    else by_date[cdate].get("last_night_avg_ms")
                ),
                hrv_weekly_average_ms=by_date[cdate].get("weekly_avg_ms"),
                resting_hr_bpm=by_date[cdate].get("resting_hr_bpm"),
                training_readiness=by_date[cdate].get("training_readiness"),
                recovery_time_hours=(
                    by_date[cdate]["recovery_time_hours"]
                    if "recovery_time_hours" in by_date[cdate]
                    else hours_from_minutes(by_date[cdate].get("recovery_time_minutes"))
                ),
                body_battery_charged=by_date[cdate].get("body_battery_charged"),
                body_battery_drained=by_date[cdate].get("body_battery_drained"),
                body_battery_change_during_sleep=by_date[cdate].get("body_battery_change"),
                average_sleep_hr_bpm=by_date[cdate].get("average_hr_bpm"),
                skin_temperature_deviation_c=by_date[cdate].get("skin_temperature_deviation_c"),
            )
            for cdate in requested
            if has_data(cdate)
        ]
        current_date = end.isoformat()
        current_point = next((point for point in points if point.date == current_date), None)
        baseline_points = [point for point in points if point.date < current_date]
        metrics: list[TrendMetric] = []
        for field, label in (
            ("sleep_score", "sleep_score"),
            ("hrv_nightly_average_ms", "hrv_nightly_average_ms"),
            ("resting_hr_bpm", "resting_hr_bpm"),
            ("training_readiness", "training_readiness"),
            ("body_battery_charged", "body_battery_charged"),
            ("body_battery_drained", "body_battery_drained"),
            ("body_battery_change_during_sleep", "body_battery_change_during_sleep"),
            ("average_sleep_hr_bpm", "average_sleep_hr_bpm"),
            ("skin_temperature_deviation_c", "skin_temperature_deviation_c"),
        ):
            samples = [
                (point.date, float(value))
                for point in baseline_points
                if (value := getattr(point, field)) is not None
            ]
            values = [value for _, value in samples]
            current_value = getattr(current_point, field) if current_point is not None else None
            baseline_average = fmean(values) if values else None
            metrics.append(
                TrendMetric(
                    metric=label,
                    current_date=current_date,
                    current=float(current_value) if current_value is not None else None,
                    recent_average=(
                        round(baseline_average, 1) if baseline_average is not None else None
                    ),
                    difference=(
                        round(float(current_value) - baseline_average, 1)
                        if current_value is not None and baseline_average is not None
                        else None
                    ),
                    percent_difference=(
                        round((float(current_value) / baseline_average - 1) * 100, 1)
                        if label != "skin_temperature_deviation_c"
                        and current_value is not None
                        and baseline_average
                        else None
                    ),
                    sample_days=len(values),
                    baseline_start=samples[0][0] if samples else None,
                    baseline_end=samples[-1][0] if samples else None,
                )
            )
            if current_value is None:
                availability.append(
                    AvailabilityNotice(
                        field=label,
                        status="missing_current",
                        message=f"Garmin did not provide {label} for {current_date}.",
                    )
                )
            if not samples:
                availability.append(
                    AvailabilityNotice(
                        field=label,
                        status="missing_baseline",
                        message=f"No preceding {label} values are available for comparison.",
                    )
                )
        if fallback_dates:
            availability.append(
                AvailabilityNotice(
                    field="hrv_nightly_average_ms",
                    status="alternate_garmin_source",
                    message=(
                        f"For {len(fallback_dates)} of {len(points)} days Garmin supplied no "
                        "nightlyAverage, so Garmin's lastNightAvg was used for the same "
                        "per-night HRV average."
                    ),
                )
            )
        availability.append(
            AvailabilityNotice(
                field="skin_temperature_deviation_c",
                status="garmin_baseline_deviation",
                message=(
                    "Garmin's deviation from the user's calibrated personal skin-temperature "
                    "baseline, not absolute or core body temperature. Percent difference is "
                    "omitted because this metric is already a signed deviation."
                ),
            )
        )
        availability.append(
            AvailabilityNotice(
                field="hrv_weekly_average_ms",
                status="series_only_no_deviation",
                message=(
                    "Garmin's weekly HRV average is already a rolling 7-day mean, so it is "
                    "reported as a series for reading drift but is deliberately given no "
                    "current-vs-baseline comparison: consecutive values share nights, and a "
                    "deviation against preceding days would double-count them. Use "
                    "hrv_nightly_average_ms for deviation."
                ),
            )
        )
        availability.append(
            AvailabilityNotice(
                field="body_battery_charged",
                status="whole_day_total",
                message=(
                    "Garmin's whole-day Body Battery charge and drain totals. The separate "
                    "body_battery_change_during_sleep field is Garmin's overnight change."
                ),
            )
        )
        return RecoveryTrend(
            days=days,
            points=points,
            metrics=metrics,
            missing_dates=[cdate for cdate in requested if not has_data(cdate)],
            availability=availability,
        )

    def get_recovery_trend(self, days: int = 7) -> dict[str, Any]:
        return self._recovery_trend(days, date.today()).compact()

    def get_training_week(self, date: str | None = None) -> dict[str, Any]:
        target = parse_date(date)
        start = target - timedelta(days=target.weekday())
        end = start + timedelta(days=6)
        items = [
            ActivitySummary(**item)
            for item in self._activity_list(start.isoformat(), end.isoformat(), MAX_ACTIVITIES)[
                "activities"
            ]
        ]
        type_counts: dict[str, int] = {}
        for item in items:
            type_name = item.activity_type or "unknown"
            type_counts[type_name] = type_counts.get(type_name, 0) + 1
        zones: dict[str, float] = {}
        aerobic_max: float | None = None
        anaerobic_max: float | None = None
        detail_count = effect_count = hr_count = 0
        if self.database is not None:
            (
                zones,
                aerobic_max,
                anaerobic_max,
                detail_count,
                effect_count,
                hr_count,
            ) = self.database.weekly_activity_aggregates(start.isoformat(), end.isoformat())
        availability: list[AvailabilityNotice] = []
        # Garmin omits distance for strength work and calories for some devices.  Summing those
        # as zero would understate the week and make an absent metric look measured, so each
        # total covers only the activities that reported it and says how many that was.
        totals = {
            "duration": _sum_present(item.duration_seconds for item in items),
            "distance": _sum_present((item.distance_m for item in items), digits=1),
            "calories": _sum_present((item.calories_kcal for item in items), digits=1),
        }
        for name, field in (
            ("duration", "total_duration_seconds"),
            ("distance", "total_distance_m"),
            ("calories", "total_calories_kcal"),
        ):
            covered = totals[name][1]
            if covered < len(items):
                availability.append(
                    partial_coverage_notice(
                        field,
                        covered,
                        len(items),
                        "Garmin reported this metric for only some activities; the total sums "
                        "those and treats the rest as missing, not zero.",
                    )
                )
        if effect_count < len(items):
            availability.append(
                partial_coverage_notice(
                    "training_effect",
                    effect_count,
                    len(items),
                    "Training-effect maxima cover only activities for which Garmin reported "
                    "a training effect.",
                )
            )
        if hr_count < len(items):
            availability.append(
                partial_coverage_notice(
                    "hr_zones_seconds",
                    hr_count,
                    len(items),
                    "HR-zone totals cover only activities for which Garmin provided zone "
                    "aggregates.",
                )
            )
        return TrainingWeek(
            week_start=start.isoformat(),
            week_end=end.isoformat(),
            activities=items,
            activity_count=len(items),
            total_duration_seconds=totals["duration"][0],
            total_distance_m=totals["distance"][0],
            total_calories_kcal=totals["calories"][0],
            duration_activity_count=totals["duration"][1],
            distance_activity_count=totals["distance"][1],
            calories_activity_count=totals["calories"][1],
            activity_type_counts=type_counts,
            hr_zones_seconds=zones,
            highest_aerobic_training_effect=aerobic_max,
            highest_anaerobic_training_effect=anaerobic_max,
            detail_activity_count=detail_count,
            training_effect_activity_count=effect_count,
            hr_zones_activity_count=hr_count,
            availability=availability,
        ).compact()

    def compare_activities(self, activity_ids: list[int]) -> dict[str, Any]:
        if not 2 <= len(activity_ids) <= 10:
            raise GarminOwlInputError("activity_ids must contain between 2 and 10 IDs")
        if len(set(activity_ids)) != len(activity_ids):
            raise GarminOwlInputError("activity_ids must be unique")
        details = [
            ActivityDetail(**self.get_activity(validate_activity_id(item))) for item in activity_ids
        ]
        deltas: list[ComparisonDelta] = []
        for field in (
            "duration_seconds",
            "distance_m",
            "average_hr_bpm",
            "average_speed_mps",
            "elevation_gain_m",
            "average_cadence",
            "average_power_w",
        ):
            values = {
                str(detail.summary.activity_id): getattr(detail.summary, field)
                for detail in details
            }
            present = [float(value) for value in values.values() if value is not None]
            deltas.append(
                ComparisonDelta(
                    metric=field,
                    values=values,
                    range=round(max(present) - min(present), 3) if len(present) >= 2 else None,
                    compared_activity_count=len(present),
                    missing_activity_count=len(values) - len(present),
                )
            )
        return ActivityComparison(activities=details, deltas=deltas).compact()

    # --- On-demand per-activity sample analysis ---------------------------------------------
    # Deliberately separate from every holistic or trend tool: nothing else calls these, and
    # their output is never folded into another tool's answer.

    def _activity_samples(self, activity_id: int) -> samples.ActivitySamples:
        """Location-free samples from the cache, or one chart read (plus identity) from Garmin."""
        validate_activity_id(activity_id)
        if self.database is not None:
            cached = self.database.get_activity_samples(activity_id)
            if cached is not None:
                return cached
        # Location columns and the geo DTO are dropped here, before anything is kept.
        series = samples.parse_activity_chart(self.client.activity_chart(activity_id))
        if series is None:
            raise GarminOwlMissingDataError(
                "Garmin has no per-sample data for this activity (manual entries have none)."
            )
        start_time, activity_type = self._activity_identity(activity_id, series)
        item = samples.ActivitySamples(activity_id, start_time, activity_type, series)
        if self.database is not None:
            self.database.put_activity_samples(item)
        return item

    def _activity_identity(
        self, activity_id: int, series: samples.ChartSeries
    ) -> tuple[str | None, str | None]:
        """Start time with Garmin's recorded UTC offset, and the activity type.

        The chart read carries only GMT timestamps, so the offset comes from the activity
        summary: the cached row when there is one, otherwise one summary read.
        """
        summary: ActivitySummary | None = None
        if self.database is not None:
            cached = self.database.get_activity(activity_id)
            summary = cached.summary if cached is not None else None
        if summary is None or summary.start_time is None:
            try:
                summary = normalize_activity_detail(
                    self.client.activity_summary(activity_id)
                ).summary
            except GarminOwlMissingDataError:
                summary = None
        if summary is not None and summary.start_time is not None:
            return summary.start_time, summary.activity_type
        fallback = local_iso(series.start_gmt_ms) if series.start_gmt_ms is not None else None
        return fallback, summary.activity_type if summary is not None else None

    def get_activity_timeseries(
        self,
        activity_id: int,
        resample_seconds: int = 10,
        metrics: Sequence[str] | None = None,
        start_distance_m: float | None = None,
        end_distance_m: float | None = None,
    ) -> dict[str, Any]:
        validate_activity_id(activity_id)
        if isinstance(resample_seconds, bool) or not 1 <= resample_seconds <= MAX_RESAMPLE_SECONDS:
            raise GarminOwlInputError(
                f"resample_seconds must be between 1 and {MAX_RESAMPLE_SECONDS}"
            )
        if metrics is not None:
            unknown = sorted(set(metrics) - set(samples.TIMESERIES_COLUMNS))
            if unknown or not metrics:
                raise GarminOwlInputError(
                    "metrics must be a non-empty list of: " + ", ".join(samples.TIMESERIES_COLUMNS)
                )
        for name, value in (
            ("start_distance_m", start_distance_m),
            ("end_distance_m", end_distance_m),
        ):
            if value is not None and value < 0:
                raise GarminOwlInputError(f"{name} must not be negative")
        if (
            start_distance_m is not None
            and end_distance_m is not None
            and start_distance_m >= end_distance_m
        ):
            raise GarminOwlInputError("start_distance_m must be less than end_distance_m")
        item = self._activity_samples(activity_id)
        analysis = samples.analyse(item.series)
        windowed = start_distance_m is not None or end_distance_m is not None
        if windowed and not analysis.has_distance:
            raise GarminOwlInputError(
                "This activity recorded no distance, so a distance window cannot be applied; "
                "omit start_distance_m and end_distance_m."
            )
        indices = samples.window_indices(analysis, start_distance_m, end_distance_m)
        if not indices:
            distance = [d for d in analysis.channel("distance_m") if d is not None]
            raise GarminOwlInputError(
                f"No samples in that distance window; this activity covers 0-{max(distance):.0f} m."
            )
        available = samples.available_columns(analysis)
        columns = (
            available
            if metrics is None
            else [c for c in available if c == "elapsed_s" or c in metrics]
        )
        resampled = samples.resample(analysis, indices, resample_seconds, columns)
        availability = samples.availability_notices(analysis)
        availability.extend(resampled.notices)
        availability.extend(samples.derived_notices(columns))
        return ActivityTimeseries(
            activity_id=activity_id,
            start_time=item.start_time,
            activity_type=item.activity_type,
            requested_resample_seconds=resample_seconds,
            resample_seconds=resampled.interval,
            start_distance_m=start_distance_m,
            end_distance_m=end_distance_m,
            row_count=len(resampled.rows),
            columns=resampled.columns,
            rows=resampled.rows,
            sampling=samples.sampling_quality(analysis),
            availability=availability,
        ).compact()

    @staticmethod
    def _validate_min_climb(min_climb_m: float) -> float:
        low, high = MIN_CLIMB_RANGE_M
        if isinstance(min_climb_m, bool) or not low <= min_climb_m <= high:
            raise GarminOwlInputError(f"min_climb_m must be between {low:g} and {high:g}")
        return float(min_climb_m)

    def get_activity_segments(self, activity_id: int, min_climb_m: float = 5) -> dict[str, Any]:
        validate_activity_id(activity_id)
        threshold = self._validate_min_climb(min_climb_m)
        item = self._activity_samples(activity_id)
        analysis = samples.analyse(item.series)
        segmenter = samples.DistanceSegmenter(threshold)
        availability = samples.availability_notices(analysis)
        segments: list[ActivitySegment] = []
        reason = segmenter.unavailable_reason(analysis)
        if reason is not None:
            availability.append(
                AvailabilityNotice(
                    field="segments",
                    status=MISSING_OR_UNSUPPORTED,
                    message="Climb/flat/descent segmentation needs distance and elevation; "
                    f"{reason}.",
                )
            )
        else:
            segments = [
                samples.segment_metrics(analysis, span) for span in segmenter.split(analysis)
            ]
            availability.append(
                derived_notice(
                    "segments",
                    f"zig-zag over the smoothed elevation profile; a climb or descent changes "
                    f"elevation by >= min_climb_m and averages >= {samples.MIN_CLIMB_GRADE_PCT:g} "
                    "% grade, everything else is flat.",
                )
            )
        listed = segments[: samples.MAX_LISTED_SEGMENTS]
        return ActivitySegments(
            activity_id=activity_id,
            start_time=item.start_time,
            activity_type=item.activity_type,
            segmenter=segmenter.name,
            min_climb_m=threshold,
            segment_count=len(listed),
            segments=listed,
            segments_total=len(segments) if len(segments) > len(listed) else None,
            cardiac_drift=samples.cardiac_drift(analysis),
            hr_vs_grade=samples.hr_vs_grade(analysis),
            sampling=samples.sampling_quality(analysis),
            availability=availability,
        ).compact()

    def compare_activity_segments(
        self,
        activity_ids: Sequence[int],
        segment: str = "largest_climb",
        reference_activity_id: int | None = None,
        start_distance_m: float | None = None,
        end_distance_m: float | None = None,
        min_climb_m: float = 5,
    ) -> dict[str, Any]:
        if not 2 <= len(activity_ids) <= MAX_COMPARED_ACTIVITIES:
            raise GarminOwlInputError(
                f"activity_ids must contain between 2 and {MAX_COMPARED_ACTIVITIES} IDs"
            )
        if len(set(activity_ids)) != len(activity_ids):
            raise GarminOwlInputError("activity_ids must be unique")
        for activity_id in activity_ids:
            validate_activity_id(activity_id)
        if segment not in SEGMENT_SELECTORS:
            raise GarminOwlInputError("segment must be 'largest_climb' or 'distance_window'")
        reference_id = activity_ids[0] if reference_activity_id is None else reference_activity_id
        if reference_id not in activity_ids:
            raise GarminOwlInputError("reference_activity_id must be one of activity_ids")
        threshold = self._validate_min_climb(min_climb_m)
        if segment == "distance_window":
            if start_distance_m is None or end_distance_m is None:
                raise GarminOwlInputError(
                    "segment 'distance_window' needs start_distance_m and end_distance_m"
                )
            if (
                start_distance_m < 0
                or end_distance_m - start_distance_m < samples.MIN_MATCH_WINDOW_M
            ):
                raise GarminOwlInputError(
                    "the distance window must start at 0 m or later and span at least "
                    f"{samples.MIN_MATCH_WINDOW_M:g} m"
                )

        reference_item = self._activity_samples(reference_id)
        reference = samples.analyse(reference_item.series)
        result = SegmentComparison(reference_activity_id=reference_id, segment=segment)
        reason = samples.DistanceSegmenter(threshold).unavailable_reason(reference)
        if reason is not None:
            raise GarminOwlInputError(
                f"The reference activity cannot be matched without GPS: {reason}."
            )
        assert reference.profile is not None
        if segment == "largest_climb":
            climbs = [
                samples.segment_metrics(reference, span)
                for span in samples.DistanceSegmenter(threshold).split(reference)
                if span.kind == "climb"
            ]
            if not climbs:
                raise GarminOwlInputError(
                    f"The reference activity has no climb of at least {threshold:g} m; lower "
                    "min_climb_m or give a distance_window."
                )
            largest = max(climbs, key=lambda climb: climb.elevation_gain_m or 0.0)
            start = largest.start_distance_m or 0.0
            end = largest.end_distance_m or 0.0
        else:
            assert start_distance_m is not None and end_distance_m is not None
            start, end = float(start_distance_m), float(end_distance_m)
        result.reference_start_distance_m = samples._round(start)
        result.reference_end_distance_m = samples._round(end)
        if end - start < samples.MIN_MATCH_WINDOW_M:
            raise GarminOwlInputError(
                f"The selected climb is shorter than {samples.MIN_MATCH_WINDOW_M:g} m; give a "
                "longer distance_window."
            )

        stopped: GarminOwlError | None = None
        for activity_id in activity_ids:
            if stopped is not None:
                result.unmatched.append(
                    UnmatchedActivity(
                        activity_id=activity_id,
                        status=_FAILURE_STATUS.get(type(stopped), RETRIEVAL_FAILED),
                        reason=f"Not read: {stopped} Call again later.",
                    )
                )
                continue
            try:
                item = (
                    reference_item
                    if activity_id == reference_id
                    else self._activity_samples(activity_id)
                )
            except GarminOwlAuthError:
                raise
            except GarminOwlMissingDataError:
                result.unmatched.append(
                    UnmatchedActivity(
                        activity_id=activity_id,
                        status=MISSING_OR_UNSUPPORTED,
                        reason="Garmin has no per-sample data for this activity.",
                    )
                )
                continue
            except GarminOwlError as exc:
                # A rate limit or outage would fail every remaining read too.
                stopped = exc
                result.unmatched.append(
                    UnmatchedActivity(
                        activity_id=activity_id,
                        status=_FAILURE_STATUS.get(type(exc), RETRIEVAL_FAILED),
                        reason=f"{exc} Call again later.",
                    )
                )
                continue
            analysis = reference if activity_id == reference_id else samples.analyse(item.series)
            unusable = samples.DistanceSegmenter(threshold).unavailable_reason(analysis)
            if unusable is not None or analysis.profile is None:
                result.unmatched.append(
                    UnmatchedActivity(
                        activity_id=activity_id,
                        status="not_matchable",
                        reason=f"Cannot be matched without GPS: {unusable or 'no profile'}.",
                    )
                )
                continue
            if activity_id == reference_id:
                match: samples.WindowMatch | str = samples.WindowMatch(
                    start, end, "reference", offset_m=0.0, scale=1.0
                )
            else:
                match = samples.match_window(reference.profile, start, end, analysis.profile)
            if isinstance(match, str):
                result.unmatched.append(
                    UnmatchedActivity(activity_id=activity_id, status="no_match", reason=match)
                )
                continue
            span = samples.span_for_window(analysis, match.start_m, match.end_m)
            if span is None:
                result.unmatched.append(
                    UnmatchedActivity(
                        activity_id=activity_id,
                        status="no_match",
                        reason="no samples inside the matched distance window",
                    )
                )
                continue
            result.matched.append(
                SegmentMatch(
                    activity_id=activity_id,
                    start_time=item.start_time,
                    reference=activity_id == reference_id,
                    match_method=match.method,
                    match_confidence=match.confidence,
                    profile_correlation=match.correlation,
                    elevation_range_ratio=match.range_ratio,
                    distance_offset_m=match.offset_m,
                    length_scale=match.scale,
                    segment=samples.segment_metrics(analysis, span),
                )
            )
        result.availability.append(
            derived_notice(
                "match_confidence",
                "the reference window's smoothed elevation, sampled every "
                f"{samples.PROFILE_STEP_M:g} m, is compared with windows shifted by up to "
                f"±{samples.MATCH_SEARCH_M:g} m and stretched by ±6 % in each activity; "
                "confidence = max(0, correlation) x elevation-range ratio, and matches below "
                f"{samples.MIN_MATCH_CONFIDENCE:g} are rejected. No GPS is used.",
            )
        )
        return result.compact()

    def get_training_context(self, date: str | None = None) -> dict[str, Any]:
        target = parse_date(date)
        cdate = target.isoformat()
        trend = self._recovery_trend(7, target)
        activity_start = (target - timedelta(days=6)).isoformat()
        comparisons = trend.metrics
        flags: list[str] = []
        for metric in comparisons:
            if not metric.percent_difference or metric.sample_days < 3:
                continue
            direction = "above" if metric.percent_difference > 0 else "below"
            flags.append(
                f"{metric.metric} is {abs(metric.percent_difference):.1f}% {direction} "
                f"the average of {metric.sample_days} available preceding days"
            )
        notices: list[AvailabilityNotice] = []
        return TrainingContext(
            date=cdate,
            daily=self._component(
                "daily_summary", lambda: DailySummary(**self.get_daily_summary(cdate)), notices
            ),
            sleep=self._component("sleep", lambda: SleepSummary(**self.get_sleep(cdate)), notices),
            hrv=self._component("hrv", lambda: HrvSummary(**self.get_hrv(cdate)), notices),
            readiness=self._component(
                "training_readiness",
                lambda: TrainingReadiness(**self.get_training_readiness(cdate)),
                notices,
            ),
            training_load=self._component(
                "training_load", lambda: TrainingLoad(**self.get_training_load(cdate)), notices
            ),
            recent_activities=[
                ActivitySummary(**item)
                for item in self._activity_list(activity_start, cdate, MAX_ACTIVITIES)["activities"]
            ],
            comparisons=comparisons,
            flags=flags,
            availability=[
                *trend.availability,
                *notices,
                AvailabilityNotice(
                    field="interpretation",
                    status="not_provided",
                    message="The caller should interpret these facts in context.",
                ),
            ],
        ).compact()

    def get_cycle(self, date: str | None = None) -> dict[str, Any]:
        """Return normalized cycle timing without raw daily logs or free text."""
        target = parse_date(date)
        cdate = target.isoformat()
        if self.database is not None and self.database.is_fresh("cycle", cdate):
            cached = self.database.get_cycle(cdate)
            if cached is not None:
                return cached.compact()
        calendar_start = (target - timedelta(days=30)).isoformat()
        calendar_end = (target + timedelta(days=60)).isoformat()
        try:
            raw_day = self.client.cycle_day(cdate)
        except GarminOwlMissingDataError:
            raw_day = None
        try:
            raw_calendar = self.client.cycle_calendar(calendar_start, calendar_end)
        except GarminOwlMissingDataError:
            raw_calendar = None
        item = normalize_cycle(raw_day, raw_calendar, cdate)
        if self.database is not None:
            self.database.put_cycle(item)
        return item.compact()
