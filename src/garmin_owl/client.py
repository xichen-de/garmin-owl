"""Narrow facade around ``python-garminconnect``: allow-listed reads and two narrow writes."""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from collections.abc import Callable
from datetime import date, timedelta
from functools import partial
from typing import Any, Protocol

from garminconnect import (
    GarminConnectAuthenticationError,
    GarminConnectConnectionError,
    GarminConnectNotFoundError,
    GarminConnectTooManyRequestsError,
)

from .auth import load_saved_client


class GarminReadAPI(Protocol):
    """Only methods this project is structurally permitted to call."""

    def get_user_summary(self, cdate: str) -> dict[str, Any]: ...
    def get_sleep_data(self, cdate: str) -> dict[str, Any]: ...
    def get_hrv_data(self, cdate: str) -> dict[str, Any] | None: ...
    def get_sleep_daily(self, startdate: str, enddate: str) -> Any: ...
    def get_hrv_data_range(self, startdate: str, enddate: str) -> Any: ...
    def get_rhr_daily(self, startdate: str, enddate: str) -> Any: ...
    def get_training_readiness(self, cdate: str) -> Any: ...
    def get_body_battery(self, startdate: str, enddate: str | None = None) -> Any: ...
    def get_stress_data(self, cdate: str) -> dict[str, Any]: ...
    def get_activities_by_date(self, startdate: str, enddate: str | None = None) -> Any: ...
    def get_activities(self, start: int = 0, limit: int = 20) -> Any: ...
    def count_activities(self) -> int: ...
    def get_devices(self) -> list[dict[str, Any]]: ...
    def get_max_metrics_range(self, start: str, end: str) -> Any: ...
    def get_activity(self, activity_id: str) -> dict[str, Any]: ...
    def get_activity_details(
        self, activity_id: str, maxchart: int = 2000, maxpoly: int = 4000
    ) -> dict[str, Any]: ...
    # Upstream 0.3.11 annotates these as dict, but live endpoints return lists.
    def get_activity_hr_in_timezones(self, activity_id: str) -> dict[str, Any] | list[Any]: ...
    def get_activity_power_in_timezones(self, activity_id: str) -> dict[str, Any] | list[Any]: ...
    def get_weigh_ins(self, startdate: str, enddate: str) -> dict[str, Any]: ...
    def get_training_status(self, cdate: str) -> dict[str, Any]: ...
    def get_max_metrics(self, cdate: str) -> dict[str, Any]: ...
    def get_endurance_score(self, startdate: str, enddate: str | None = None) -> dict[str, Any]: ...
    def get_hill_score(self, startdate: str, enddate: str | None = None) -> dict[str, Any]: ...
    def get_heart_rate_zones(self) -> Any: ...
    def get_power_zones(self) -> Any: ...
    def get_running_tolerance(self, startdate: str, enddate: str, aggregation: str) -> Any: ...
    def get_menstrual_data_for_date(self, fordate: str) -> dict[str, Any]: ...
    def get_menstrual_calendar_data(self, startdate: str, enddate: str) -> dict[str, Any]: ...
    def get_lifestyle_behaviors(self, cdate: str) -> Any: ...
    def get_lifestyle_logging_data(self, cdate: str) -> Any: ...


class GarminNoteWriteAPI(Protocol):
    """The one upstream method the activity-note write may call."""

    def set_activity_description(self, activity_id: str, description: str) -> Any: ...


class GarminSymptomWriteAPI(Protocol):
    """The upstream methods the symptom writes may call; nothing here can delete."""

    def log_lifestyle_behavior(
        self, behavior_id: int, cdate: str, logged: bool = True, amount: int | None = None
    ) -> Any: ...
    def create_lifestyle_behaviors(self, behaviors: list[dict[str, Any]]) -> Any: ...
    def set_tracked_lifestyle_behaviors(
        self, behavior_ids: list[int], cdate: str | None = None
    ) -> Any: ...


class GarminOwlError(RuntimeError):
    """Safe, stable error intended for an MCP client."""


class GarminOwlAuthError(GarminOwlError):
    pass


class GarminOwlRateLimitError(GarminOwlError):
    pass


class GarminOwlRequestError(GarminOwlError):
    """Garmin rejected the request itself (HTTP 4xx); retrying the same request cannot help."""


class GarminOwlUnavailableError(GarminOwlError):
    pass


class GarminOwlNetworkError(GarminOwlUnavailableError):
    pass


class GarminOwlServerError(GarminOwlUnavailableError):
    pass


class GarminOwlResponseError(GarminOwlUnavailableError):
    """Garmin answered, but not in a shape garmin-owl understands."""


class GarminOwlMissingDataError(GarminOwlError):
    pass


# Zone reads that fail this way mean the activity or device has no such breakdown.
_ZONES_ABSENT = (GarminOwlMissingDataError, GarminOwlRequestError, GarminOwlResponseError)


# Per-sample chart rows requested from Garmin's activity details read. Verified live: Garmin
# returns every stored sample up to this size (totalMetricsCount == metricsCount), which covers
# about 2.7 hours of 1-second recording or 12 hours of smart recording.
ACTIVITY_CHART_MAX_SAMPLES = 10_000

# Garmin's daily Body Battery report answers HTTP 400 for ranges longer than 31 days
# (verified live; 31 succeeds, 32 fails).
BODY_BATTERY_RANGE_DAYS = 31
# Verified live: Garmin's daily stress stats answer HTTP 400 beyond 28 days.
STRESS_RANGE_DAYS = 28
_STRESS_DAILY_URL = "/usersummary-service/stats/stress/daily"
_STATUS_IN_MESSAGE = re.compile(r"(?:\(|API Error |HTTP )([1-5]\d\d)\b")
_NETWORK_ERROR_NAMES = frozenset(
    {"ConnectionError", "ConnectTimeout", "ReadTimeout", "Timeout", "SSLError", "ProxyError"}
)


def _status_code(exc: BaseException) -> int | None:
    """HTTP status of an upstream failure, from its response or its fixed message prefix."""
    for candidate in (exc, getattr(exc, "response", None)):
        status = getattr(candidate, "status_code", None)
        if isinstance(status, int):
            return status
    match = _STATUS_IN_MESSAGE.search(str(exc))
    return int(match.group(1)) if match else None


def _has_network_cause(exc: BaseException) -> bool:
    """Whether a transport failure (DNS, refused connection, timeout, TLS) caused ``exc``."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        # requests and curl_cffi define parallel hierarchies; match both by class name.
        if isinstance(current, OSError | TimeoutError) or any(
            cls.__name__ in _NETWORK_ERROR_NAMES for cls in type(current).__mro__
        ):
            return True
        current = current.__cause__ or current.__context__
    return False


def _connection_error(exc: BaseException) -> GarminOwlError:
    """Classify upstream's catch-all connection error by what actually went wrong."""
    status = _status_code(exc)
    if status is not None and 400 <= status < 500:
        return GarminOwlRequestError(
            f"Garmin rejected this request as invalid or too large (HTTP {status}). Check the "
            "dates and ranges, or ask for a shorter period; retrying it unchanged will not help."
        )
    if status is not None and status >= 500:
        return GarminOwlServerError(
            f"Garmin Connect returned a server error (HTTP {status}). Try again later; "
            "garmin-owl does not auto-retry."
        )
    if _has_network_cause(exc):
        return GarminOwlNetworkError(
            "Could not reach Garmin Connect (network error or timeout). Check the connection "
            "and try again later; garmin-owl does not auto-retry."
        )
    return GarminOwlResponseError(
        "Garmin Connect answered this read with an unusable response; its private API may "
        "have changed."
    )


def _safe_call[T](call: Callable[[], T]) -> T:
    """Translate upstream errors without returning sensitive response details."""
    try:
        return call()
    except GarminConnectTooManyRequestsError:
        raise GarminOwlRateLimitError(
            "Garmin rate limit reached (HTTP 429). Wait several minutes before trying again; "
            "garmin-owl does not auto-retry."
        ) from None
    except GarminConnectAuthenticationError:
        raise GarminOwlAuthError(
            "Garmin authentication expired or was rejected. Run `garmin-owl-auth` in a terminal."
        ) from None
    except GarminConnectNotFoundError:
        raise GarminOwlMissingDataError(
            "Garmin returned no data for this request; the metric may be unsupported."
        ) from None
    except GarminConnectConnectionError as exc:
        raise _connection_error(exc) from None
    except (KeyError, TypeError, ValueError):
        raise GarminOwlResponseError(
            "Garmin returned an unexpected response shape; its private API may have changed."
        ) from None
    except OSError as exc:
        # A transport failure that escaped upstream's own translation.
        raise _connection_error(exc) from None


def _safe_write[T](call: Callable[[], T]) -> T:
    """Like ``_safe_call`` for upstream's PUT, which skips its own error translation."""

    def translated() -> T:
        try:
            return call()
        except GarminConnectConnectionError as exc:
            status = _status_code(exc)
            if status == 401:
                raise GarminConnectAuthenticationError("rejected") from None
            if status == 429:
                raise GarminConnectTooManyRequestsError("rate limited") from None
            if status is not None and 400 <= status < 500:
                raise GarminOwlRequestError(
                    f"Garmin rejected this update (HTTP {status}); retrying it unchanged will "
                    "not help."
                ) from None
            raise

    return _safe_call(translated)


class ActivityNoteWriter:
    """Sets one activity's description; holds no other write access."""

    def __init__(self, api: GarminNoteWriteAPI) -> None:
        self.__api = api

    def set_description(self, activity_id: int, description: str) -> None:
        _safe_write(lambda: self.__api.set_activity_description(str(activity_id), description))


class SymptomWriter:
    """Logs, creates and tracks lifestyle items; ``symptoms.py`` decides which are allowed."""

    def __init__(self, api: GarminSymptomWriteAPI) -> None:
        self.__api = api

    def log(self, item_id: int, day: str, present: bool, amount: int | None) -> None:
        _safe_write(
            lambda: self.__api.log_lifestyle_behavior(item_id, day, logged=present, amount=amount)
        )

    def create_item(self, name: str, takes_amount: bool) -> None:
        item = {"name": name, "measurement_type": "QUANTITY" if takes_amount else "NONE"}
        _safe_write(lambda: self.__api.create_lifestyle_behaviors([item]))

    def track(self, item_ids: list[int], day: str) -> None:
        """Replaces Garmin's whole tracked list, so pass every item that should stay on it."""
        _safe_write(lambda: self.__api.set_tracked_lifestyle_behaviors(item_ids, day))


class GarminDataClient:
    """Explicit allow-list of Garmin reads; no generic request or mutation access.

    ``note_writer`` and ``symptom_writer`` hand out the only, separate write paths. They share
    this client's session so two clients never rotate the same refresh token.
    """

    def __init__(self, api: GarminReadAPI | None = None) -> None:
        self.__api: GarminReadAPI = api if api is not None else _safe_call(load_saved_client)
        self.__calls: Counter[str] = Counter()
        self.cache_identity: str | None = None
        # Kept in memory only, to confirm an activity is the user's own before a note write.
        self.profile_id: int | None = None
        if api is None:
            # Resolve identity from the authenticated service, not the cached profile sidecar.
            profile = _safe_call(
                lambda: self.__api.connectapi(  # type: ignore[attr-defined]
                    "/userprofile-service/socialProfile", timeout=8
                )
            )
            identity = profile.get("displayName") if isinstance(profile, dict) else None
            if not isinstance(identity, str) or not identity.strip():
                raise GarminOwlAuthError("Cannot establish Garmin account identity for the cache.")
            profile_id = profile.get("profileId")
            self.profile_id = profile_id if isinstance(profile_id, int) else None
            # Reads must use the same authenticated profile as the cache binding, even
            # when the local session sidecar still describes a previous sign-in.
            self.__api.display_name = identity  # type: ignore[union-attr]
            if self.profile_id is not None:
                # Upstream names this profile when it changes the tracked lifestyle items.
                self.__api.profile_id = self.profile_id  # type: ignore[union-attr]
            self.cache_identity = hashlib.sha256(identity.encode()).hexdigest()

    def _read[T](self, endpoint: str, call: Callable[[], T]) -> T:
        self.__calls[endpoint] += 1
        return _safe_call(call)

    def note_writer(self) -> ActivityNoteWriter:
        self.__calls["activity note update"] += 1
        return ActivityNoteWriter(self.__api)  # type: ignore[arg-type]

    def symptom_writer(self) -> SymptomWriter:
        self.__calls["symptom update"] += 1
        return SymptomWriter(self.__api)  # type: ignore[arg-type]

    def lifestyle_behaviors(self, cdate: str) -> Any:
        return self._read("lifestyle items", lambda: self.__api.get_lifestyle_behaviors(cdate))

    def lifestyle_log(self, cdate: str) -> Any:
        return self._read("lifestyle log", lambda: self.__api.get_lifestyle_logging_data(cdate))

    @staticmethod
    def is_definite_refusal(error: GarminOwlError) -> bool:
        """Whether Garmin answered that it did not apply the request."""
        return isinstance(
            error,
            GarminOwlAuthError
            | GarminOwlRateLimitError
            | GarminOwlRequestError
            | GarminOwlMissingDataError,
        )

    def request_counts(self) -> dict[str, int]:
        return dict(sorted(self.__calls.items()))

    def reset_request_counts(self) -> None:
        self.__calls.clear()

    def daily_summary(self, cdate: str) -> Any:
        return self._read("daily summary", lambda: self.__api.get_user_summary(cdate))

    def sleep(self, cdate: str) -> Any:
        return self._read("sleep", lambda: self.__api.get_sleep_data(cdate))

    def hrv(self, cdate: str) -> Any:
        return self._read("HRV", lambda: self.__api.get_hrv_data(cdate))

    def sleep_range(self, startdate: str, enddate: str) -> Any:
        return self._read("sleep range", lambda: self.__api.get_sleep_daily(startdate, enddate))

    def hrv_range(self, startdate: str, enddate: str) -> Any:
        return self._read("HRV range", lambda: self.__api.get_hrv_data_range(startdate, enddate))

    def resting_hr_range(self, startdate: str, enddate: str) -> Any:
        return self._read("resting HR range", lambda: self.__api.get_rhr_daily(startdate, enddate))

    def training_readiness(self, cdate: str) -> Any:
        return self._read("training readiness", lambda: self.__api.get_training_readiness(cdate))

    def body_battery(self, cdate: str) -> Any:
        return self._read("body battery", lambda: self.__api.get_body_battery(cdate, cdate))

    def body_battery_range(self, startdate: str, enddate: str) -> list[Any]:
        """Read daily Body Battery reports, split into chunks Garmin accepts."""
        result: list[Any] = []
        start, end = date.fromisoformat(startdate), date.fromisoformat(enddate)
        while start <= end:
            chunk_end = min(start + timedelta(days=BODY_BATTERY_RANGE_DAYS - 1), end)
            chunk = self._read(
                "body battery range",
                partial(self.__api.get_body_battery, start.isoformat(), chunk_end.isoformat()),
            )
            result.extend(chunk if isinstance(chunk, list) else [chunk])
            start = chunk_end + timedelta(days=1)
        return result

    def stress(self, cdate: str) -> Any:
        return self._read("stress", lambda: self.__api.get_stress_data(cdate))

    def stress_range(self, startdate: str, enddate: str) -> Any:
        """Read Garmin's per-day stress stats for at most 28 days.

        python-garminconnect wraps only the weekly variant of this endpoint, so the fixed path
        is called directly. Both dates are re-validated here so nothing else reaches the URL.
        """
        start, end = date.fromisoformat(startdate), date.fromisoformat(enddate)
        if not start <= end < start + timedelta(days=STRESS_RANGE_DAYS):
            raise ValueError("stress range must span 1-28 days")
        path = f"{_STRESS_DAILY_URL}/{start.isoformat()}/{end.isoformat()}"
        return self._read(
            "stress range",
            lambda: self.__api.connectapi(path),  # type: ignore[attr-defined]
        )

    def activities(self, startdate: str, enddate: str, limit: int | None = None) -> Any:
        """Read activities for an explicit inclusive date range only.

        The unbounded "most recent N activities" read is deliberately not exposed: it cannot be
        anchored to a requested date, so a historical question could be answered with today's
        training.  ``limit=None`` keeps every activity upstream already paged through.
        """
        data = self._read(
            "activities", lambda: self.__api.get_activities_by_date(startdate, enddate)
        )
        return data[:limit] if limit is not None and isinstance(data, list) else data

    def activity_page(self, offset: int, limit: int) -> Any:
        """Read activities by position, newest first (offset 0 is the most recent)."""
        return self._read("activity page", lambda: self.__api.get_activities(offset, limit))

    def activity_count(self) -> int:
        return self._read("activity count", self.__api.count_activities)

    def devices(self) -> Any:
        return self._read("devices", self.__api.get_devices)

    def max_metrics_range(self, startdate: str, enddate: str) -> Any:
        return self._read(
            "max metrics range", lambda: self.__api.get_max_metrics_range(startdate, enddate)
        )

    def activity_summary(self, activity_id: int) -> Any:
        activity_key = str(activity_id)
        return self._read("activity detail", lambda: self.__api.get_activity(activity_key))

    def activity_chart(self, activity_id: int) -> Any:
        """Read one activity's per-sample chart data, without the GPS polyline.

        ``maxpoly=0`` asks Garmin for no track. Garmin still sends latitude/longitude columns
        and a ``geoPolylineDTO`` with start/end points and a bounding box, so callers must pass
        the response straight to ``activity_series.parse_activity_chart``, which reads only an
        allow-list of non-location metrics.
        """
        activity_key = str(activity_id)
        return self._read(
            "activity chart",
            lambda: self.__api.get_activity_details(
                activity_key, maxchart=ACTIVITY_CHART_MAX_SAMPLES, maxpoly=0
            ),
        )

    def activity_zones(self, activity_id: int, *, power: bool = True) -> tuple[Any, Any]:
        """Read zone aggregates; ``power=False`` skips the power read for activities without
        power, which Garmin answers with nothing useful.

        Only answers meaning "this activity has no such breakdown" are absorbed as None. A rate
        limit, outage or authentication failure propagates, so a detail missing its zones is
        never returned or cached as if Garmin had none.
        """
        activity_key = str(activity_id)
        try:
            hr_zones = self._read(
                "activity HR zones",
                lambda: self.__api.get_activity_hr_in_timezones(activity_key),
            )
        except _ZONES_ABSENT:
            hr_zones = None
        power_zones = None
        if power:
            try:
                power_zones = self._read(
                    "activity power zones",
                    lambda: self.__api.get_activity_power_in_timezones(activity_key),
                )
            except _ZONES_ABSENT:
                power_zones = None
        return hr_zones, power_zones

    def activity(self, activity_id: int) -> tuple[Any, Any, Any]:
        summary = self.activity_summary(activity_id)
        return (summary, *self.activity_zones(activity_id))

    def body_composition(self, startdate: str, enddate: str) -> Any:
        return self._read("body composition", lambda: self.__api.get_weigh_ins(startdate, enddate))

    def training_status(self, cdate: str) -> Any:
        return self._read("training status", lambda: self.__api.get_training_status(cdate))

    def max_metrics(self, cdate: str) -> Any:
        return self._read("max metrics", lambda: self.__api.get_max_metrics(cdate))

    def endurance_score(self, cdate: str) -> Any:
        return self._read("endurance score", lambda: self.__api.get_endurance_score(cdate))

    def hill_score(self, cdate: str) -> Any:
        return self._read("hill score", lambda: self.__api.get_hill_score(cdate))

    def training_zones(self) -> tuple[Any, Any]:
        try:
            heart_rate = self._read("heart rate zones", self.__api.get_heart_rate_zones)
        except GarminOwlMissingDataError:
            heart_rate = None
        try:
            power = self._read("power zones", self.__api.get_power_zones)
        except GarminOwlMissingDataError:
            power = None
        return heart_rate, power

    def running_tolerance(self, startdate: str, enddate: str) -> Any:
        return self._read(
            "running tolerance",
            lambda: self.__api.get_running_tolerance(startdate, enddate, "daily"),
        )

    def cycle_day(self, cdate: str) -> Any:
        return self._read("cycle day", lambda: self.__api.get_menstrual_data_for_date(cdate))

    def cycle_calendar(self, startdate: str, enddate: str) -> Any:
        return self._read(
            "cycle calendar",
            lambda: self.__api.get_menstrual_calendar_data(startdate, enddate),
        )
