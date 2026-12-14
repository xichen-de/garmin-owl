"""Normalized local SQLite history and cache.

Only explicit scalar fields are stored.  Raw Garmin responses and credentials never enter
this database.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import sys
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, date, datetime, time, timedelta
from functools import wraps
from pathlib import Path
from typing import Any, Concatenate, cast

from .activity_series import CHANNELS, ActivitySamples, ChartSeries
from .models import (
    SKIN_TEMPERATURE_BASIS,
    ActivityDetail,
    ActivityLap,
    ActivitySummary,
    BodyBatterySummary,
    BodyCompositionEntry,
    CacheInfo,
    CycleSummary,
    DailySummary,
    HrvSummary,
    SleepSummary,
    StressSummary,
    TrainingLoad,
    TrainingReadiness,
)
from .normalize import hours_from_minutes
from .notices import (
    MISSING_OR_UNSUPPORTED,
    TRAINING_LOAD_SOURCES,
    body_battery_notice,
    cycle_derived_notices,
    cycle_notices,
    unavailable_source_notice,
    unlabeled_status_notice,
    zone_notice,
)

# Bump whenever stored values change meaning or format, and add a step to ``_migrate`` that
# invalidates the affected rows. A cache is checked against this when opened and on every
# transaction, so an update can never serve rows written in an older format.
SCHEMA_VERSION = 11
_STALE = "1970-01-01T00:00:00+00:00"
_logger = logging.getLogger(__name__)
TODAY_TTL = timedelta(minutes=20)
# A calendar day keeps changing after midnight: watches and scales upload late, and Garmin
# recomputes some daily aggregates. Treat a day as settled only at noon the following day, and
# trust a stored row indefinitely only when it was *fetched* after that moment.
DAY_SETTLES_AT = time(12, 0)


def default_db_path() -> Path:
    """Use native local storage, ignoring relative XDG paths on Linux."""
    if sys.platform == "linux":
        xdg_data_home = os.environ.get("XDG_DATA_HOME", "")
        base = Path(xdg_data_home)
        if not xdg_data_home or not base.is_absolute():
            base = Path.home() / ".local/share"
    else:
        base = Path.home() / "Library/Application Support"
    return base / "garmin-owl/garmin.sqlite"


SCHEMA = """
CREATE TABLE IF NOT EXISTS cache_owner (
  id INTEGER PRIMARY KEY CHECK(id=1), fingerprint TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS daily_metrics (
  date TEXT PRIMARY KEY, steps INTEGER, distance_m REAL, active_calories_kcal REAL,
  total_calories_kcal REAL, resting_hr_bpm INTEGER, min_hr_bpm INTEGER, max_hr_bpm INTEGER,
  average_stress INTEGER, max_stress INTEGER, body_battery_charged INTEGER,
  body_battery_drained INTEGER, floors_ascended REAL, floors_descended REAL,
  moderate_intensity_minutes INTEGER, vigorous_intensity_minutes INTEGER,
  training_readiness INTEGER, readiness_level TEXT, readiness_feedback TEXT,
  readiness_timestamp TEXT, recovery_time_minutes INTEGER,
  active_seconds INTEGER, highly_active_seconds INTEGER, sedentary_seconds INTEGER,
  daily_step_goal INTEGER, intensity_minutes_goal INTEGER,
  last_seven_days_avg_resting_hr_bpm INTEGER, body_battery_during_sleep INTEGER,
  body_battery_at_wake INTEGER, average_waking_respiration REAL,
  highest_respiration REAL, lowest_respiration REAL, average_spo2_percent REAL,
  lowest_spo2_percent REAL, readiness_sleep_score INTEGER,
  readiness_hrv_factor_percent REAL, readiness_acute_load_factor_percent REAL,
  readiness_sleep_history_factor_percent REAL, readiness_stress_history_factor_percent REAL,
  readiness_hrv_factor_feedback TEXT, readiness_acute_load_factor_feedback TEXT,
  readiness_sleep_history_factor_feedback TEXT, readiness_sleep_score_factor_feedback TEXT,
  readiness_stress_history_factor_feedback TEXT, readiness_recovery_time_factor_feedback TEXT,
  readiness_recovery_time_change_phrase TEXT, fetched_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sleep (
  date TEXT PRIMARY KEY, sleep_score INTEGER, total_sleep_seconds INTEGER,
  deep_sleep_seconds INTEGER, light_sleep_seconds INTEGER, rem_sleep_seconds INTEGER,
  awake_seconds INTEGER, sleep_start TEXT, sleep_end TEXT, respiration_avg REAL,
  respiration_min REAL, respiration_max REAL, spo2_avg REAL, spo2_min REAL,
  average_hr_bpm REAL, average_stress REAL, nap_seconds INTEGER, awake_count INTEGER,
  restless_moments_count INTEGER, sleep_need_minutes INTEGER,
  sleep_need_baseline_minutes INTEGER, sleep_need_feedback TEXT,
  sleep_alignment_status TEXT, skin_temperature_deviation_c REAL,
  skin_temperature_calibration_days INTEGER, body_battery_change INTEGER,
  sleep_score_feedback TEXT,
  fetched_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS hrv (
  date TEXT PRIMARY KEY, status TEXT, nightly_avg_ms REAL, weekly_avg_ms REAL,
  last_night_avg_ms REAL, baseline_low_ms REAL, baseline_high_ms REAL,
  fetched_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS training_status (
  date TEXT PRIMARY KEY, training_status TEXT, acute_load REAL, load_ratio REAL,
  vo2_max REAL, endurance_score REAL, hill_score REAL, training_status_code INTEGER,
  chronic_load REAL, acwr_percent REAL, acwr_status TEXT, acwr_feedback TEXT,
  optimal_load_min REAL, optimal_load_max REAL, weekly_load REAL,
  low_aerobic_load REAL, low_aerobic_target_min REAL, low_aerobic_target_max REAL,
  high_aerobic_load REAL, high_aerobic_target_min REAL, high_aerobic_target_max REAL,
  anaerobic_load REAL, anaerobic_target_min REAL, anaerobic_target_max REAL,
  load_focus_feedback TEXT, heat_acclimation_percent REAL,
  altitude_acclimation_percent REAL,
  unavailable_sources TEXT, fetched_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS body_battery (
  date TEXT PRIMARY KEY, charged INTEGER, drained INTEGER, start_level INTEGER,
  end_level INTEGER, highest_level INTEGER, lowest_level INTEGER, data_status TEXT,
  fetched_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS stress (
  date TEXT PRIMARY KEY, average_stress INTEGER, max_stress INTEGER,
  stress_duration_seconds INTEGER, rest_duration_seconds INTEGER, low_duration_seconds INTEGER,
  medium_duration_seconds INTEGER, high_duration_seconds INTEGER, fetched_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS activities (
  activity_id INTEGER PRIMARY KEY, start_time TEXT, date TEXT, name TEXT, activity_type TEXT,
  duration_seconds REAL, elapsed_seconds REAL, distance_m REAL, calories_kcal REAL,
  average_hr_bpm REAL, max_hr_bpm REAL, average_speed_mps REAL, elevation_gain_m REAL,
  average_cadence REAL, average_power_w REAL, aerobic_training_effect REAL,
  anaerobic_training_effect REAL, training_effect_label TEXT, fetched_at TEXT NOT NULL,
  detail_fetched_at TEXT, hr_zones_status TEXT, power_zones_status TEXT,
  moving_duration_seconds REAL, average_moving_speed_mps REAL, elevation_loss_m REAL,
  average_stride_length_m REAL, steps INTEGER, recovery_hr_bpm INTEGER,
  average_respiration REAL, lowest_respiration REAL, highest_respiration REAL,
  max_cadence REAL, max_power_w REAL, normalized_power_w REAL,
  training_stress_score REAL, intensity_factor REAL, activity_training_load REAL,
  vo2_max REAL, moderate_intensity_minutes INTEGER, vigorous_intensity_minutes INTEGER,
  description TEXT, perceived_effort REAL, feel TEXT, resting_calories_kcal REAL,
  estimated_sweat_loss_ml REAL, body_battery_change INTEGER,
  anaerobic_training_effect_label TEXT, primary_benefit TEXT
);
CREATE INDEX IF NOT EXISTS idx_activities_date ON activities(date);
CREATE TABLE IF NOT EXISTS activity_laps (
  activity_id INTEGER NOT NULL, lap_index INTEGER NOT NULL, start_time TEXT,
  duration_seconds REAL, distance_m REAL, average_hr_bpm REAL, max_hr_bpm REAL,
  average_cadence REAL, average_power_w REAL, PRIMARY KEY(activity_id, lap_index),
  FOREIGN KEY(activity_id) REFERENCES activities(activity_id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS activity_hr_zones (
  activity_id INTEGER NOT NULL, zone TEXT NOT NULL, seconds REAL NOT NULL,
  PRIMARY KEY(activity_id, zone),
  FOREIGN KEY(activity_id) REFERENCES activities(activity_id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS activity_power_zones (
  activity_id INTEGER NOT NULL, zone TEXT NOT NULL, seconds REAL NOT NULL,
  PRIMARY KEY(activity_id, zone),
  FOREIGN KEY(activity_id) REFERENCES activities(activity_id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS body_composition (
  timestamp TEXT PRIMARY KEY, weight_kg REAL, bmi REAL, body_fat_percent REAL,
  body_water_percent REAL, muscle_mass_kg REAL, bone_mass_kg REAL,
  visceral_fat_rating REAL, fetched_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sync_state (
  resource TEXT NOT NULL, key TEXT NOT NULL, fetched_at TEXT NOT NULL,
  PRIMARY KEY(resource, key)
);
CREATE TABLE IF NOT EXISTS cycle_metrics (
  date TEXT PRIMARY KEY, phase TEXT, phase_code INTEGER, day_in_cycle INTEGER,
  cycle_start_date TEXT, period_length_days INTEGER, cycle_type TEXT,
  days_until_next_phase INTEGER, predicted_cycle_length_days INTEGER,
  fertile_window_start TEXT, fertile_window_end TEXT,
  next_predicted_cycle_start TEXT, data_status TEXT, fetched_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS daily_series (
  date TEXT NOT NULL, metric TEXT NOT NULL, source TEXT NOT NULL, value REAL,
  fetched_at TEXT NOT NULL, PRIMARY KEY(date, metric)
);
CREATE INDEX IF NOT EXISTS idx_daily_series_source ON daily_series(source, date);
CREATE TABLE IF NOT EXISTS activity_hr_zone_floors (
  activity_id INTEGER NOT NULL, zone TEXT NOT NULL, low_bpm INTEGER NOT NULL,
  PRIMARY KEY(activity_id, zone),
  FOREIGN KEY(activity_id) REFERENCES activities(activity_id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS metadata_cache (
  key TEXT PRIMARY KEY, payload TEXT NOT NULL, fetched_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS activity_sample_sets (
  activity_id INTEGER PRIMARY KEY, start_time TEXT, activity_type TEXT, date TEXT,
  cadence_unit TEXT, garmin_total_samples INTEGER, fetched_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS activity_samples (
  activity_id INTEGER NOT NULL, sample_index INTEGER NOT NULL, elapsed_s REAL NOT NULL,
  timer_s REAL, moving_s REAL, distance_m REAL, hr_bpm REAL, speed_mps REAL, cadence REAL,
  elevation_m REAL, respiration_brpm REAL, PRIMARY KEY(activity_id, sample_index)
);
"""

# Columns added after the first release of a table, applied to caches created earlier.
ADDED_COLUMNS: tuple[tuple[str, str, str], ...] = (
    ("training_status", "unavailable_sources", "TEXT"),
    ("training_status", "training_status_code", "INTEGER"),
    ("cycle_metrics", "data_status", "TEXT"),
    *(
        ("daily_metrics", name, kind)
        for name, kind in (
            ("active_seconds", "INTEGER"),
            ("highly_active_seconds", "INTEGER"),
            ("sedentary_seconds", "INTEGER"),
            ("daily_step_goal", "INTEGER"),
            ("intensity_minutes_goal", "INTEGER"),
            ("last_seven_days_avg_resting_hr_bpm", "INTEGER"),
            ("body_battery_during_sleep", "INTEGER"),
            ("body_battery_at_wake", "INTEGER"),
            ("average_waking_respiration", "REAL"),
            ("highest_respiration", "REAL"),
            ("lowest_respiration", "REAL"),
            ("average_spo2_percent", "REAL"),
            ("lowest_spo2_percent", "REAL"),
            ("readiness_sleep_score", "INTEGER"),
            ("readiness_hrv_factor_percent", "REAL"),
            ("readiness_acute_load_factor_percent", "REAL"),
            ("readiness_sleep_history_factor_percent", "REAL"),
            ("readiness_stress_history_factor_percent", "REAL"),
            ("readiness_hrv_factor_feedback", "TEXT"),
            ("readiness_acute_load_factor_feedback", "TEXT"),
            ("readiness_sleep_history_factor_feedback", "TEXT"),
            ("readiness_sleep_score_factor_feedback", "TEXT"),
            ("readiness_stress_history_factor_feedback", "TEXT"),
            ("readiness_recovery_time_factor_feedback", "TEXT"),
            ("readiness_recovery_time_change_phrase", "TEXT"),
        )
    ),
    *(
        ("sleep", name, kind)
        for name, kind in (
            ("average_hr_bpm", "REAL"),
            ("average_stress", "REAL"),
            ("nap_seconds", "INTEGER"),
            ("awake_count", "INTEGER"),
            ("restless_moments_count", "INTEGER"),
            ("sleep_need_minutes", "INTEGER"),
            ("sleep_need_baseline_minutes", "INTEGER"),
            ("sleep_need_feedback", "TEXT"),
            ("sleep_alignment_status", "TEXT"),
            ("skin_temperature_deviation_c", "REAL"),
            ("skin_temperature_calibration_days", "INTEGER"),
            ("body_battery_change", "INTEGER"),
            ("sleep_score_feedback", "TEXT"),
        )
    ),
    *(
        ("training_status", name, kind)
        for name, kind in (
            ("chronic_load", "REAL"),
            ("acwr_percent", "REAL"),
            ("acwr_status", "TEXT"),
            ("acwr_feedback", "TEXT"),
            ("optimal_load_min", "REAL"),
            ("optimal_load_max", "REAL"),
            ("weekly_load", "REAL"),
            ("low_aerobic_load", "REAL"),
            ("low_aerobic_target_min", "REAL"),
            ("low_aerobic_target_max", "REAL"),
            ("high_aerobic_load", "REAL"),
            ("high_aerobic_target_min", "REAL"),
            ("high_aerobic_target_max", "REAL"),
            ("anaerobic_load", "REAL"),
            ("anaerobic_target_min", "REAL"),
            ("anaerobic_target_max", "REAL"),
            ("load_focus_feedback", "TEXT"),
            ("heat_acclimation_percent", "REAL"),
            ("altitude_acclimation_percent", "REAL"),
        )
    ),
    *(
        ("activities", name, kind)
        for name, kind in (
            ("moving_duration_seconds", "REAL"),
            ("average_moving_speed_mps", "REAL"),
            ("elevation_loss_m", "REAL"),
            ("average_stride_length_m", "REAL"),
            ("steps", "INTEGER"),
            ("recovery_hr_bpm", "INTEGER"),
            ("average_respiration", "REAL"),
            ("lowest_respiration", "REAL"),
            ("highest_respiration", "REAL"),
            ("max_cadence", "REAL"),
            ("max_power_w", "REAL"),
            ("normalized_power_w", "REAL"),
            ("training_stress_score", "REAL"),
            ("intensity_factor", "REAL"),
            ("activity_training_load", "REAL"),
            ("vo2_max", "REAL"),
            ("moderate_intensity_minutes", "INTEGER"),
            ("vigorous_intensity_minutes", "INTEGER"),
            ("description", "TEXT"),
            ("perceived_effort", "REAL"),
            ("feel", "TEXT"),
            ("resting_calories_kcal", "REAL"),
            ("estimated_sweat_loss_ml", "REAL"),
            ("body_battery_change", "INTEGER"),
            ("anaerobic_training_effect_label", "TEXT"),
            ("primary_benefit", "TEXT"),
        )
    ),
)


# Metrics an activity either measured or did not; Garmin's 0.0 means "not measured".
_MEASURED_COLUMNS = {
    "activities": (
        "distance_m",
        "average_speed_mps",
        "average_moving_speed_mps",
        "moving_duration_seconds",
        "average_stride_length_m",
        "average_cadence",
        "max_cadence",
        "average_power_w",
        "max_power_w",
        "normalized_power_w",
    ),
    "activity_laps": ("distance_m", "average_cadence", "average_power_w"),
}
_ONE_DECIMAL_COLUMNS = {
    "sleep": (
        "respiration_avg",
        "respiration_min",
        "respiration_max",
        "spo2_avg",
        "spo2_min",
        "average_hr_bpm",
        "average_stress",
    ),
    "daily_metrics": (
        "average_waking_respiration",
        "highest_respiration",
        "lowest_respiration",
        "average_spo2_percent",
        "lowest_spo2_percent",
    ),
    "activities": (
        "average_respiration",
        "lowest_respiration",
        "highest_respiration",
        "average_hr_bpm",
        "max_hr_bpm",
    ),
}


def utc_now() -> datetime:
    return datetime.now(UTC)


def _timestamp(now: datetime | None = None) -> str:
    return (now or utc_now()).isoformat()


def _activity_date(item: ActivitySummary) -> str | None:
    return item.start_time[:10] if item.start_time and len(item.start_time) >= 10 else None


class GarminOwlCacheError(RuntimeError):
    """A cache configuration error whose message is safe to show to callers."""


def _discard_unreadable[**P, R](
    table: str, key: str, *, keyed: tuple[str, ...] = (), ranged: tuple[str, ...] = ()
) -> Callable[
    [Callable[Concatenate[GarminDatabase, Any, P], R | None]],
    Callable[Concatenate[GarminDatabase, Any, P], R | None],
]:
    """Treat a stored row that no longer fits its model as a cache miss, never a failure.

    The row is deleted together with its freshness record, so the next read fetches it from
    Garmin again instead of failing on every call until the cache is cleared by hand.
    """

    def decorator(
        read: Callable[Concatenate[GarminDatabase, Any, P], R | None],
    ) -> Callable[Concatenate[GarminDatabase, Any, P], R | None]:
        @wraps(read)
        def wrapper(
            self: GarminDatabase, value: Any, /, *args: P.args, **kwargs: P.kwargs
        ) -> R | None:
            try:
                return read(self, value, *args, **kwargs)
            except (KeyError, TypeError, ValueError):  # pydantic ValidationError is a ValueError
                _logger.warning("Discarding an unreadable cached %s row", table)
                with self.connect() as connection:
                    connection.execute(f"DELETE FROM {table} WHERE {key}=?", (value,))
                    for resource in keyed:
                        connection.execute(
                            "DELETE FROM sync_state WHERE resource=? AND key=?",
                            (resource, str(value)),
                        )
                    for resource in ranged:
                        connection.execute("DELETE FROM sync_state WHERE resource=?", (resource,))
                return None

        return wrapper

    return decorator


class GarminDatabase:
    """Small explicit repository around the normalized schema."""

    def __init__(self, path: Path | str | None = None) -> None:
        env_path = os.environ.get("GARMIN_OWL_DB")
        self.path = Path(path or env_path or default_db_path()).expanduser()
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # One connection per repository instead of one per query: a single tool call can issue
        # dozens of small reads, and reopening SQLite (plus its pragmas) each time dominated them.
        # MCP runs synchronous tools on worker threads, so access is serialized by a lock.
        self._lock = threading.RLock()
        self._transaction_depth = 0
        self._initializing = False
        self._connection = self._open()
        if self._stored_version() > SCHEMA_VERSION:
            self._set_aside_newer_cache()
        self.initialize()

    def _open(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, check_same_thread=False)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    def _stored_version(self) -> int:
        return int(self._connection.execute("PRAGMA user_version").fetchone()[0])

    def _set_aside_newer_cache(self) -> None:
        """Keep a cache written by a newer garmin-owl intact and start a fresh one.

        This version cannot interpret the newer layout, and failing every read until the user
        clears the cache by hand is worse than re-fetching from Garmin. The newer file is
        renamed rather than deleted, so returning to the newer version loses nothing.
        """
        version = self._stored_version()
        self._connection.close()
        target = self.path.with_name(f"{self.path.name}.schema-{version}")
        suffix = 1
        while target.exists():
            suffix += 1
            target = self.path.with_name(f"{self.path.name}.schema-{version}.{suffix}")
        self.path.rename(target)
        for extra in ("-journal", "-wal", "-shm"):
            sidecar = self.path.with_name(self.path.name + extra)
            if sidecar.exists():
                sidecar.rename(target.with_name(target.name + extra))
        _logger.warning(
            "garmin-owl cache schema %d is newer than this version supports (%d); "
            "kept it as %s and started a new cache.",
            version,
            SCHEMA_VERSION,
            target,
        )
        self._connection = self._open()

    def close(self) -> None:
        with self._lock:
            self._connection.close()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        """Yield the shared connection as one transaction: commit on success, else roll back."""
        with self._lock:
            outermost = self._transaction_depth == 0
            self._transaction_depth += 1
            try:
                if outermost and not self._initializing:
                    self._check_version()
                yield self._connection
                if outermost:
                    self._connection.commit()
            except BaseException:
                if outermost:
                    self._connection.rollback()
                raise
            finally:
                self._transaction_depth -= 1

    def _check_version(self) -> None:
        """Re-check the stored layout on every transaction, not only when the cache opens.

        Another garmin-owl process (an update, garmin-owl-sync, garmin-owl-cache-clear) can
        change the file while this server keeps running.
        """
        version = self._stored_version()
        if version == SCHEMA_VERSION:
            return
        if version > SCHEMA_VERSION:
            raise GarminOwlCacheError(
                f"The local cache was upgraded to schema {version} by a newer garmin-owl while "
                f"this one (schema {SCHEMA_VERSION}) was running. Restart the app to use the "
                "newer version."
            )
        self.initialize()

    def bind_account(self, fingerprint: str) -> None:
        """Bind the cache to one account; never serve rows cached for another.

        Rows of unknown ownership come from caches written before accounts were recorded.
        They cannot be attributed safely, so they are discarded and re-fetched for the
        signed-in account instead of blocking every read until the user clears them by hand.
        """
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            owner = connection.execute("SELECT fingerprint FROM cache_owner WHERE id=1").fetchone()
            if owner is not None:
                if owner[0] != fingerprint:
                    raise GarminOwlCacheError(
                        "Cache belongs to another Garmin account. Use a separate GARMIN_OWL_DB."
                    )
                return
            tables = connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name != 'cache_owner'"
            ).fetchall()
            names = ['"' + str(row[0]).replace('"', '""') + '"' for row in tables]
            if any(
                connection.execute(f"SELECT 1 FROM {name} LIMIT 1").fetchone() for name in names
            ):
                _logger.warning("Discarding cached Garmin rows of unknown account ownership")
                # Children first, so foreign keys never see an orphaned row.
                for name in sorted(names, key=lambda name: not name.startswith('"activity_')):
                    connection.execute(f"DELETE FROM {name}")
            connection.execute("INSERT INTO cache_owner VALUES(1,?)", (fingerprint,))

    def replace_activities(self, start: str, end: str, items: list[ActivitySummary]) -> None:
        """Reconcile a complete successful range in one transaction, retaining kept details."""
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            retained = {item.activity_id for item in items}
            existing = connection.execute(
                "SELECT activity_id FROM activities WHERE date BETWEEN ? AND ?", (start, end)
            ).fetchall()
            connection.executemany(
                "DELETE FROM activities WHERE activity_id=?",
                [(row[0],) for row in existing if row[0] not in retained],
            )
            for item in items:
                self.put_activity_summary(item)
            self.mark_synced("activities", f"{start}:{end}")

    def replace_body_composition(
        self, start: str, end: str, items: list[BodyCompositionEntry]
    ) -> None:
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "DELETE FROM body_composition WHERE substr(timestamp,1,10) BETWEEN ? AND ?",
                (start, end),
            )
            self.put_body_composition(items)
            self.mark_synced("body_composition", f"{start}:{end}")

    def initialize(self) -> None:
        self._initializing = True
        try:
            with self.connect() as connection:
                version = int(connection.execute("PRAGMA user_version").fetchone()[0])
                if version > SCHEMA_VERSION:
                    raise GarminOwlCacheError(
                        f"Unsupported garmin-owl cache schema {version}; expected "
                        f"{SCHEMA_VERSION}. Update garmin-owl."
                    )
                self._migrate(connection, version)
        finally:
            self._initializing = False
        try:
            self.path.chmod(0o600)
        except OSError:
            pass

    @staticmethod
    def _migrate(connection: sqlite3.Connection, version: int) -> None:
        # Idempotent: also restores any table or column missing from a current-version file.
        connection.executescript(SCHEMA)
        existing: dict[str, set[str]] = {}
        for table, column, column_type in ADDED_COLUMNS:
            if table not in existing:
                existing[table] = {
                    str(row["name"])
                    for row in connection.execute(f"PRAGMA table_info({table})").fetchall()
                }
            if column not in existing[table]:
                connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {column_type}")
                existing[table].add(column)
        if version < 5:
            # Version 5 exposes additional scalars from reads that older rows already
            # claimed were complete. Preserve the normalized cache, but make those rows
            # stale once so the next relevant read can populate the new fields.
            old_stamp = "1970-01-01T00:00:00+00:00"
            connection.execute("UPDATE daily_metrics SET fetched_at=?", (old_stamp,))
            connection.execute("UPDATE sleep SET fetched_at=?", (old_stamp,))
            connection.execute(
                "UPDATE activities SET fetched_at=?, detail_fetched_at=NULL", (old_stamp,)
            )
            connection.execute(
                "DELETE FROM sync_state WHERE resource IN "
                "('activities','training_load','readiness')"
            )
        if version < 6:
            # Version 6 stores the user's activity notes and ratings. Rows cached earlier
            # never captured them, so re-read each activity's detail and each activity list
            # once. Backdating rather than clearing the detail stamp keeps weekly detail
            # coverage intact.
            connection.execute(
                "UPDATE activities SET detail_fetched_at=? WHERE detail_fetched_at IS NOT NULL",
                ("1970-01-01T00:00:00+00:00",),
            )
            connection.execute("DELETE FROM sync_state WHERE resource='activities'")
        if version < 8:
            # Version 8 stores every timestamp as ISO 8601 with an explicit offset, built
            # from Garmin's GMT value. Older rows held Garmin's local wall time encoded as
            # if it were UTC (sleep) or offset-less strings, which callers misread by the
            # user's UTC offset. Drop the ambiguous values and make the rows stale so the
            # next read re-fetches them. Weigh-ins are keyed by timestamp, so re-read them.
            connection.execute(
                "UPDATE sleep SET sleep_start=NULL, sleep_end=NULL, fetched_at=?", (_STALE,)
            )
            connection.execute("UPDATE daily_metrics SET readiness_timestamp=NULL")
            connection.execute(
                "UPDATE activities SET fetched_at=:stale, detail_fetched_at="
                "CASE WHEN detail_fetched_at IS NULL THEN NULL ELSE :stale END",
                {"stale": _STALE},
            )
            connection.execute("DELETE FROM body_composition")
            connection.execute(
                "DELETE FROM sync_state WHERE resource IN "
                "('activities','readiness','body_composition')"
            )
        if version < 9:
            # Version 9 corrects values in place; nothing needs re-fetching. Stride length was
            # stored in Garmin's centimetres, Garmin's 0.0 for unmeasured activity metrics was
            # kept as a measured zero, and float32 noise (26.940000534057617) and -0.0 were
            # stored unrounded.
            connection.execute(
                "UPDATE activities SET average_stride_length_m=average_stride_length_m/100.0 "
                "WHERE average_stride_length_m IS NOT NULL"
            )
            for table, columns in _MEASURED_COLUMNS.items():
                for column in columns:
                    connection.execute(f"UPDATE {table} SET {column}=NULL WHERE {column}<=0")
            for table, columns in _ONE_DECIMAL_COLUMNS.items():
                for column in columns:
                    connection.execute(f"UPDATE {table} SET {column}=ROUND({column},1)+0.0")
            connection.execute(
                "UPDATE sleep SET skin_temperature_deviation_c=0.0 "
                "WHERE skin_temperature_deviation_c=0"
            )
        if version < 10:
            # Version 10 keeps the HR-zone floors Garmin applied to each activity. Details cached
            # earlier never stored them, so each is re-read once when next requested.
            connection.execute(
                "UPDATE activities SET detail_fetched_at=? WHERE detail_fetched_at IS NOT NULL",
                (_STALE,),
            )
        if version < 11:
            # Version 11 keeps estimated sweat loss, Body Battery change, resting
            # calories and Garmin's primary benefit. Lists and details cached earlier never
            # stored them, so each is re-read once when next requested.
            connection.execute(
                "UPDATE activities SET fetched_at=:stale, detail_fetched_at="
                "CASE WHEN detail_fetched_at IS NULL THEN NULL ELSE :stale END",
                {"stale": _STALE},
            )
            connection.execute("DELETE FROM sync_state WHERE resource='activities'")
        connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    def _upsert(
        self,
        table: str,
        key: str,
        values: Mapping[str, Any],
        connection: sqlite3.Connection | None = None,
    ) -> bool:
        if connection is None:
            with self.connect() as owned:
                return self._upsert(table, key, values, owned)
        columns = list(values)
        placeholders = ", ".join("?" for _ in columns)
        updates = ", ".join(f"{column}=excluded.{column}" for column in columns if column != key)
        existed = connection.execute(
            f"SELECT 1 FROM {table} WHERE {key} = ?", (values[key],)
        ).fetchone()
        connection.execute(
            f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({placeholders}) "
            f"ON CONFLICT({key}) DO UPDATE SET {updates}",
            tuple(values[column] for column in columns),
        )
        return existed is None

    def fetched_at(self, resource: str, key: str) -> datetime | None:
        table = {
            "daily": "daily_metrics",
            "sleep": "sleep",
            "hrv": "hrv",
            "cycle": "cycle_metrics",
            "body_battery": "body_battery",
            "stress": "stress",
        }.get(resource)
        with self.connect() as connection:
            if table:
                row = connection.execute(
                    f"SELECT fetched_at FROM {table} WHERE date = ?", (key,)
                ).fetchone()
            else:
                row = connection.execute(
                    "SELECT fetched_at FROM sync_state WHERE resource = ? AND key = ?",
                    (resource, key),
                ).fetchone()
        return datetime.fromisoformat(row[0]) if row else None

    @staticmethod
    def settled_at(target: date, tzinfo: Any) -> datetime:
        """Local moment after which ``target`` can no longer gain late device uploads."""
        return datetime.combine(target + timedelta(days=1), DAY_SETTLES_AT, tzinfo=tzinfo)

    def is_current(self, target: date, fetched: datetime, current: datetime) -> bool:
        """Decide whether a row captured at ``fetched`` still represents ``target`` fully.

        A row is authoritative only if it was captured after its day settled.  A row captured
        earlier may have observed a partially synchronized day, so it is reused only briefly
        and is re-fetched once the day has settled.
        """
        comparable = fetched.astimezone(current.tzinfo)
        settled = self.settled_at(target, current.tzinfo)
        if comparable >= settled:
            return True
        return current < settled and current - comparable < TODAY_TTL

    def is_fresh(
        self, resource: str, key: str, *, now: datetime | None = None, force: bool = False
    ) -> bool:
        if force:
            return False
        fetched = self.fetched_at(resource, key)
        if fetched is None:
            return False
        current = now or datetime.now().astimezone()
        return self.is_current(date.fromisoformat(key), fetched, current)

    def mark_synced(self, resource: str, key: str, *, now: datetime | None = None) -> None:
        with self.connect() as connection:
            connection.execute(
                "INSERT INTO sync_state(resource,key,fetched_at) VALUES(?,?,?) "
                "ON CONFLICT(resource,key) DO UPDATE SET fetched_at=excluded.fetched_at",
                (resource, key, _timestamp(now)),
            )

    def is_range_fresh(
        self,
        resource: str,
        start: str,
        end: str,
        *,
        now: datetime | None = None,
        force: bool = False,
    ) -> bool:
        if force:
            return False
        fetched = self.fetched_at(resource, f"{start}:{end}")
        if fetched is None:
            return False
        current = now or datetime.now().astimezone()
        # The range is only as settled as its last day; a range captured mid-window may be
        # missing activities that synchronized afterwards.
        return self.is_current(date.fromisoformat(end), fetched, current)

    def is_activity_range_fresh(
        self,
        start: str,
        end: str,
        *,
        now: datetime | None = None,
        force: bool = False,
    ) -> bool:
        return self.is_range_fresh("activities", start, end, now=now, force=force)

    def put_daily(
        self,
        item: DailySummary,
        readiness: TrainingReadiness | None = None,
        *,
        now: datetime | None = None,
    ) -> bool:
        return self._upsert(
            "daily_metrics",
            "date",
            {
                "date": item.date,
                "steps": item.steps,
                "distance_m": item.distance_m,
                "active_calories_kcal": item.active_calories_kcal,
                "total_calories_kcal": item.total_calories_kcal,
                "resting_hr_bpm": item.resting_hr_bpm,
                "min_hr_bpm": item.min_hr_bpm,
                "max_hr_bpm": item.max_hr_bpm,
                "average_stress": item.average_stress,
                "max_stress": item.max_stress,
                "body_battery_charged": item.body_battery_charged,
                "body_battery_drained": item.body_battery_drained,
                "floors_ascended": item.floors_ascended,
                "floors_descended": item.floors_descended,
                "moderate_intensity_minutes": item.moderate_intensity_minutes,
                "vigorous_intensity_minutes": item.vigorous_intensity_minutes,
                "active_seconds": item.active_seconds,
                "highly_active_seconds": item.highly_active_seconds,
                "sedentary_seconds": item.sedentary_seconds,
                "daily_step_goal": item.daily_step_goal,
                "intensity_minutes_goal": item.intensity_minutes_goal,
                "last_seven_days_avg_resting_hr_bpm": (item.last_seven_days_avg_resting_hr_bpm),
                "body_battery_during_sleep": item.body_battery_during_sleep,
                "body_battery_at_wake": item.body_battery_at_wake,
                "average_waking_respiration": item.average_waking_respiration,
                "highest_respiration": item.highest_respiration,
                "lowest_respiration": item.lowest_respiration,
                "average_spo2_percent": item.average_spo2_percent,
                "lowest_spo2_percent": item.lowest_spo2_percent,
                "training_readiness": readiness.score if readiness else None,
                "readiness_level": readiness.level if readiness else None,
                "readiness_feedback": readiness.feedback if readiness else None,
                "readiness_timestamp": readiness.timestamp if readiness else None,
                "recovery_time_minutes": (
                    round(readiness.recovery_time_hours * 60)
                    if readiness and readiness.recovery_time_hours is not None
                    else None
                ),
                "readiness_sleep_score": readiness.sleep_score if readiness else None,
                "readiness_hrv_factor_percent": (
                    readiness.hrv_factor_percent if readiness else None
                ),
                "readiness_acute_load_factor_percent": (
                    readiness.acute_load_factor_percent if readiness else None
                ),
                "readiness_sleep_history_factor_percent": (
                    readiness.sleep_history_factor_percent if readiness else None
                ),
                "readiness_stress_history_factor_percent": (
                    readiness.stress_history_factor_percent if readiness else None
                ),
                "readiness_hrv_factor_feedback": (
                    readiness.hrv_factor_feedback if readiness else None
                ),
                "readiness_acute_load_factor_feedback": (
                    readiness.acute_load_factor_feedback if readiness else None
                ),
                "readiness_sleep_history_factor_feedback": (
                    readiness.sleep_history_factor_feedback if readiness else None
                ),
                "readiness_sleep_score_factor_feedback": (
                    readiness.sleep_score_factor_feedback if readiness else None
                ),
                "readiness_stress_history_factor_feedback": (
                    readiness.stress_history_factor_feedback if readiness else None
                ),
                "readiness_recovery_time_factor_feedback": (
                    readiness.recovery_time_factor_feedback if readiness else None
                ),
                "readiness_recovery_time_change_phrase": (
                    readiness.recovery_time_change_phrase if readiness else None
                ),
                "fetched_at": _timestamp(now),
            },
        )

    @_discard_unreadable("daily_metrics", "date", keyed=("readiness",))
    def get_daily(self, cdate: str) -> DailySummary | None:
        row = self._row("daily_metrics", "date", cdate)
        return DailySummary(**dict(row)) if row else None

    @_discard_unreadable("daily_metrics", "date", keyed=("readiness",))
    def get_readiness(self, cdate: str) -> TrainingReadiness | None:
        row = self._row("daily_metrics", "date", cdate)
        if not row:
            return None
        return TrainingReadiness(
            date=cdate,
            score=row["training_readiness"],
            level=row["readiness_level"],
            feedback=row["readiness_feedback"],
            timestamp=row["readiness_timestamp"],
            recovery_time_hours=hours_from_minutes(row["recovery_time_minutes"]),
            sleep_score=row["readiness_sleep_score"],
            hrv_factor_percent=row["readiness_hrv_factor_percent"],
            acute_load_factor_percent=row["readiness_acute_load_factor_percent"],
            sleep_history_factor_percent=row["readiness_sleep_history_factor_percent"],
            stress_history_factor_percent=row["readiness_stress_history_factor_percent"],
            hrv_factor_feedback=row["readiness_hrv_factor_feedback"],
            acute_load_factor_feedback=row["readiness_acute_load_factor_feedback"],
            sleep_history_factor_feedback=row["readiness_sleep_history_factor_feedback"],
            sleep_score_factor_feedback=row["readiness_sleep_score_factor_feedback"],
            stress_history_factor_feedback=row["readiness_stress_history_factor_feedback"],
            recovery_time_factor_feedback=row["readiness_recovery_time_factor_feedback"],
            recovery_time_change_phrase=row["readiness_recovery_time_change_phrase"],
        )

    def put_sleep(self, item: SleepSummary, *, now: datetime | None = None) -> bool:
        return self._upsert(
            "sleep",
            "date",
            {
                "date": item.date,
                "sleep_score": item.sleep_score,
                "total_sleep_seconds": item.total_sleep_seconds,
                "deep_sleep_seconds": item.deep_sleep_seconds,
                "light_sleep_seconds": item.light_sleep_seconds,
                "rem_sleep_seconds": item.rem_sleep_seconds,
                "awake_seconds": item.awake_seconds,
                "sleep_start": item.sleep_start,
                "sleep_end": item.sleep_end,
                "respiration_avg": item.average_respiration,
                "respiration_min": item.lowest_respiration,
                "respiration_max": item.highest_respiration,
                "spo2_avg": item.average_spo2_percent,
                "spo2_min": item.lowest_spo2_percent,
                "average_hr_bpm": item.average_hr_bpm,
                "average_stress": item.average_stress,
                "nap_seconds": item.nap_seconds,
                "awake_count": item.awake_count,
                "restless_moments_count": item.restless_moments_count,
                "sleep_need_minutes": item.sleep_need_minutes,
                "sleep_need_baseline_minutes": item.sleep_need_baseline_minutes,
                "sleep_need_feedback": item.sleep_need_feedback,
                "sleep_alignment_status": item.sleep_alignment_status,
                "skin_temperature_deviation_c": item.skin_temperature_deviation_c,
                "skin_temperature_calibration_days": item.skin_temperature_calibration_days,
                "body_battery_change": item.body_battery_change,
                "sleep_score_feedback": item.sleep_score_feedback,
                "fetched_at": _timestamp(now),
            },
        )

    @_discard_unreadable("sleep", "date")
    def get_sleep(self, cdate: str) -> SleepSummary | None:
        row = self._row("sleep", "date", cdate)
        if not row:
            return None
        data = dict(row)
        aliases = {
            "respiration_avg": "average_respiration",
            "respiration_min": "lowest_respiration",
            "respiration_max": "highest_respiration",
            "spo2_avg": "average_spo2_percent",
            "spo2_min": "lowest_spo2_percent",
        }
        for old, new in aliases.items():
            data[new] = data.pop(old)
        if data.get("skin_temperature_deviation_c") is not None:
            data["skin_temperature_basis"] = SKIN_TEMPERATURE_BASIS
        return SleepSummary(**data)

    def put_hrv(self, item: HrvSummary, *, now: datetime | None = None) -> bool:
        return self._upsert(
            "hrv",
            "date",
            {
                "date": item.date,
                "status": item.status,
                "nightly_avg_ms": item.nightly_average_ms,
                "weekly_avg_ms": item.weekly_average_ms,
                "last_night_avg_ms": item.last_night_average_ms,
                "baseline_low_ms": item.baseline_low_ms,
                "baseline_high_ms": item.baseline_high_ms,
                "fetched_at": _timestamp(now),
            },
        )

    @_discard_unreadable("hrv", "date")
    def get_hrv(self, cdate: str) -> HrvSummary | None:
        row = self._row("hrv", "date", cdate)
        if not row:
            return None
        data = dict(row)
        aliases = {
            "nightly_avg_ms": "nightly_average_ms",
            "weekly_avg_ms": "weekly_average_ms",
            "last_night_avg_ms": "last_night_average_ms",
        }
        for old, new in aliases.items():
            data[new] = data.pop(old)
        return HrvSummary(**data)

    def put_training_load(self, item: TrainingLoad, *, now: datetime | None = None) -> bool:
        # Availability notices are regenerated on read from the source names, so that a cached
        # row cannot silently lose the record of which Garmin reads were unavailable.
        unavailable = sorted(
            {
                notice.field
                for notice in item.availability
                if notice.status == MISSING_OR_UNSUPPORTED and notice.field in TRAINING_LOAD_SOURCES
            }
        )
        return self._upsert(
            "training_status",
            "date",
            {
                **item.model_dump(exclude={"availability"}),
                "unavailable_sources": ",".join(unavailable) or None,
                "fetched_at": _timestamp(now),
            },
        )

    @_discard_unreadable("training_status", "date", keyed=("training_load",))
    def get_training_load(self, cdate: str) -> TrainingLoad | None:
        row = self._row("training_status", "date", cdate)
        if not row:
            return None
        data = dict(row)
        unavailable = str(data.pop("unavailable_sources") or "")
        item = TrainingLoad(
            **data,
            availability=[
                unavailable_source_notice(source) for source in unavailable.split(",") if source
            ],
        )
        # Rebuilt rather than stored: it is fully determined by the two status columns, and a
        # cached row must not lose the warning that the code carries no Garmin label.
        if item.training_status is None and item.training_status_code is not None:
            item.availability.insert(0, unlabeled_status_notice(item.training_status_code))
        return item

    def put_body_battery(self, item: BodyBatterySummary, *, now: datetime | None = None) -> bool:
        return self._upsert(
            "body_battery",
            "date",
            {
                "date": item.date,
                "charged": item.charged,
                "drained": item.drained,
                "start_level": item.start_level,
                "end_level": item.end_level,
                "highest_level": item.highest_level,
                "lowest_level": item.lowest_level,
                "data_status": next((notice.status for notice in item.availability), None),
                "fetched_at": _timestamp(now),
            },
        )

    @_discard_unreadable("body_battery", "date")
    def get_body_battery(self, cdate: str) -> BodyBatterySummary | None:
        row = self._row("body_battery", "date", cdate)
        if not row:
            return None
        data = dict(row)
        status = data.pop("data_status")
        return BodyBatterySummary(
            **data,
            availability=([body_battery_notice(str(status), cdate)] if status else []),
        )

    def put_stress(self, item: StressSummary, *, now: datetime | None = None) -> bool:
        return self._upsert(
            "stress",
            "date",
            {
                **item.model_dump(exclude={"timeseries", "availability"}),
                "fetched_at": _timestamp(now),
            },
        )

    @_discard_unreadable("stress", "date")
    def get_stress(self, cdate: str) -> StressSummary | None:
        row = self._row("stress", "date", cdate)
        return StressSummary(**dict(row)) if row else None

    def put_activity_summary(self, item: ActivitySummary, *, now: datetime | None = None) -> bool:
        values = item.model_dump(
            exclude={
                "hr_zones_seconds",
                "aerobic_training_effect",
                "anaerobic_training_effect",
                "training_effect_label",
                "has_description",
            }
        )
        values.update(
            {
                "aerobic_training_effect": item.aerobic_training_effect,
                "anaerobic_training_effect": item.anaerobic_training_effect,
                "training_effect_label": item.training_effect_label,
            }
        )
        values.update({"date": _activity_date(item), "fetched_at": _timestamp(now)})
        columns = list(values)
        with self.connect() as connection:
            existed = connection.execute(
                "SELECT 1 FROM activities WHERE activity_id=?", (item.activity_id,)
            ).fetchone()
            updates = ", ".join(
                f"{column}=COALESCE(excluded.{column},activities.{column})"
                for column in columns
                if column != "activity_id"
            )
            connection.execute(
                f"INSERT INTO activities ({', '.join(columns)}) "
                f"VALUES ({', '.join('?' for _ in columns)}) "
                f"ON CONFLICT(activity_id) DO UPDATE SET {updates}",
                tuple(values[column] for column in columns),
            )
            if item.hr_zones_seconds:
                connection.execute(
                    "DELETE FROM activity_hr_zones WHERE activity_id=?", (item.activity_id,)
                )
                connection.executemany(
                    "INSERT INTO activity_hr_zones(activity_id,zone,seconds) VALUES(?,?,?)",
                    [
                        (item.activity_id, zone, seconds)
                        for zone, seconds in item.hr_zones_seconds.items()
                    ],
                )
                connection.execute(
                    "UPDATE activities SET hr_zones_status='available' WHERE activity_id=?",
                    (item.activity_id,),
                )
        return existed is None

    def invalidate_activity_note(self, activity_id: int, description: str | None) -> None:
        """Drop cached copies of a note that was just written.

        ``description`` is what Garmin now holds, or None when that is unknown. Detail and
        listings are re-read from Garmin on the next request.
        """
        with self.connect() as connection:
            connection.execute(
                "UPDATE activities SET description=?, detail_fetched_at=NULL WHERE activity_id=?",
                (description or None, activity_id),
            )
            connection.execute("DELETE FROM sync_state WHERE resource='activities'")

    def put_activity_detail(self, item: ActivityDetail, *, now: datetime | None = None) -> bool:
        inserted = self.put_activity_summary(item.summary, now=now)
        stamp = _timestamp(now)
        with self.connect() as connection:
            # The summary upsert keeps a stored note or rating when a read omits it, so a list
            # read that lacks them can never erase them. The detail read is authoritative, which
            # is how a note or rating removed in Garmin Connect disappears here too.
            connection.execute(
                "UPDATE activities SET aerobic_training_effect=?, anaerobic_training_effect=?, "
                "training_effect_label=?, detail_fetched_at=?, hr_zones_status=?, "
                "power_zones_status=?, description=?, perceived_effort=?, feel=? "
                "WHERE activity_id=?",
                (
                    item.training_effect_aerobic,
                    item.training_effect_anaerobic,
                    item.training_effect_label,
                    stamp,
                    next(
                        (
                            notice.status
                            for notice in item.availability
                            if notice.field == "hr_zones_seconds"
                        ),
                        "available",
                    ),
                    next(
                        (
                            notice.status
                            for notice in item.availability
                            if notice.field == "power_zones_seconds"
                        ),
                        "available",
                    ),
                    item.summary.description,
                    item.summary.perceived_effort,
                    item.summary.feel,
                    item.summary.activity_id,
                ),
            )
            connection.execute(
                "DELETE FROM activity_laps WHERE activity_id=?", (item.summary.activity_id,)
            )
            connection.executemany(
                "INSERT INTO activity_laps VALUES(?,?,?,?,?,?,?,?,?)",
                [
                    (
                        item.summary.activity_id,
                        lap.lap_index if lap.lap_index is not None else index,
                        lap.start_time,
                        lap.duration_seconds,
                        lap.distance_m,
                        lap.average_hr_bpm,
                        lap.max_hr_bpm,
                        lap.average_cadence,
                        lap.average_power_w,
                    )
                    for index, lap in enumerate(item.laps, 1)
                ],
            )
            connection.execute(
                "DELETE FROM activity_hr_zone_floors WHERE activity_id=?",
                (item.summary.activity_id,),
            )
            connection.executemany(
                "INSERT INTO activity_hr_zone_floors(activity_id,zone,low_bpm) VALUES(?,?,?)",
                [
                    (item.summary.activity_id, zone, low)
                    for zone, low in (item.hr_zone_floors_bpm or {}).items()
                ],
            )
            for table, zones in (
                ("activity_hr_zones", item.hr_zones_seconds),
                ("activity_power_zones", item.power_zones_seconds),
            ):
                connection.execute(
                    f"DELETE FROM {table} WHERE activity_id=?", (item.summary.activity_id,)
                )
                connection.executemany(
                    f"INSERT INTO {table}(activity_id,zone,seconds) VALUES(?,?,?)",
                    [(item.summary.activity_id, zone, seconds) for zone, seconds in zones.items()],
                )
        return inserted

    @_discard_unreadable("activities", "activity_id", ranged=("activities",))
    def get_activity(
        self,
        activity_id: int,
        *,
        require_detail: bool = False,
        now: datetime | None = None,
    ) -> ActivityDetail | None:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT * FROM activities WHERE activity_id = ?", (activity_id,)
            ).fetchone()
            if not row:
                return None
            if require_detail and not self._detail_is_current(row, now):
                # Detail captured while the activity's day was still synchronizing can be
                # missing laps or zone time that arrived later, and Garmin lets activities be
                # edited afterwards.  Re-fetch instead of serving it forever.
                return None
            lap_rows = connection.execute(
                "SELECT * FROM activity_laps WHERE activity_id=? ORDER BY lap_index", (activity_id,)
            ).fetchall()
            hr = connection.execute(
                "SELECT zone,seconds FROM activity_hr_zones WHERE activity_id=?", (activity_id,)
            ).fetchall()
            power = connection.execute(
                "SELECT zone,seconds FROM activity_power_zones WHERE activity_id=?", (activity_id,)
            ).fetchall()
            floors = connection.execute(
                "SELECT zone,low_bpm FROM activity_hr_zone_floors WHERE activity_id=?",
                (activity_id,),
            ).fetchall()
        zones = {str(item["zone"]): float(item["seconds"]) for item in hr}
        summary = ActivitySummary(**dict(row), hr_zones_seconds=zones or None).model_copy(
            update={
                "aerobic_training_effect": None,
                "anaerobic_training_effect": None,
                "training_effect_label": None,
                "hr_zones_seconds": None,
            }
        )
        # Rounded exactly as normalize_activity_detail does, so cache hits match live reads.
        total = round(sum(zones.values()), 2) or None
        coverage = (
            round(total / summary.duration_seconds * 100, 1)
            if total is not None and summary.duration_seconds
            else None
        )
        return ActivityDetail(
            summary=summary,
            training_effect_aerobic=row["aerobic_training_effect"],
            training_effect_anaerobic=row["anaerobic_training_effect"],
            training_effect_label=row["training_effect_label"],
            laps=[ActivityLap(**dict(item)) for item in lap_rows],
            hr_zones_seconds=zones,
            power_zones_seconds={str(item["zone"]): float(item["seconds"]) for item in power},
            hr_zones_total_seconds=total,
            activity_duration_seconds=summary.duration_seconds,
            hr_zone_coverage_percent=coverage,
            hr_zone_floors_bpm={str(item["zone"]): int(item["low_bpm"]) for item in floors} or None,
            availability=[
                zone_notice(field, str(status))
                for field, status in (
                    ("hr_zones_seconds", row["hr_zones_status"]),
                    ("power_zones_seconds", row["power_zones_status"]),
                )
                if status not in (None, "available")
            ],
        )

    def _detail_is_current(self, row: sqlite3.Row, now: datetime | None) -> bool:
        stamp = row["detail_fetched_at"]
        if stamp is None:
            return False
        activity_date = row["date"]
        if activity_date is None:
            return True
        return self.is_current(
            date.fromisoformat(str(activity_date)),
            datetime.fromisoformat(str(stamp)),
            now or datetime.now().astimezone(),
        )

    def list_activities(
        self,
        start_date: str,
        end_date: str,
        *,
        limit: int | None = 100,
        activity_type: str | None = None,
    ) -> list[ActivitySummary]:
        sql = "SELECT * FROM activities WHERE date BETWEEN ? AND ?"
        parameters: list[Any] = [start_date, end_date]
        if activity_type:
            sql += " AND lower(activity_type)=lower(?)"
            parameters.append(activity_type)
        sql += " ORDER BY start_time DESC, activity_id DESC LIMIT ?"
        # SQLite reads a negative limit as "no limit".
        parameters.append(-1 if limit is None else limit)
        with self.connect() as connection:
            rows = connection.execute(sql, parameters).fetchall()
            ids = [int(row["activity_id"]) for row in rows]
            zone_rows = (
                connection.execute(
                    f"SELECT activity_id,zone,seconds FROM activity_hr_zones "
                    f"WHERE activity_id IN ({', '.join('?' for _ in ids)})",
                    ids,
                ).fetchall()
                if ids
                else []
            )
        zones: dict[int, dict[str, float]] = {}
        for row in zone_rows:
            zones.setdefault(int(row["activity_id"]), {})[str(row["zone"])] = float(row["seconds"])
        return [
            ActivitySummary(**dict(row), hr_zones_seconds=zones.get(int(row["activity_id"])))
            for row in rows
        ]

    def weekly_activity_aggregates(
        self, start_date: str, end_date: str
    ) -> tuple[dict[str, float], float | None, float | None, int, int, int]:
        """Return detail-backed weekly aggregates together with their activity coverage."""
        with self.connect() as connection:
            zone_rows = connection.execute(
                "SELECT z.zone AS zone, SUM(z.seconds) AS seconds FROM activity_hr_zones z "
                "JOIN activities a ON a.activity_id = z.activity_id "
                "WHERE a.date BETWEEN ? AND ? GROUP BY z.zone",
                (start_date, end_date),
            ).fetchall()
            effect_row = connection.execute(
                "SELECT MAX(aerobic_training_effect) AS aerobic, "
                "MAX(anaerobic_training_effect) AS anaerobic FROM activities "
                "WHERE date BETWEEN ? AND ?",
                (start_date, end_date),
            ).fetchone()
            coverage_row = connection.execute(
                "SELECT "
                "COUNT(CASE WHEN detail_fetched_at IS NOT NULL THEN 1 END) AS detail_count, "
                "COUNT(CASE WHEN aerobic_training_effect IS NOT NULL "
                "OR anaerobic_training_effect IS NOT NULL THEN 1 END) AS effect_count, "
                "COUNT(CASE WHEN hr_zones_status='available' THEN 1 END) AS hr_count "
                "FROM activities WHERE date BETWEEN ? AND ?",
                (start_date, end_date),
            ).fetchone()
        zones = {str(row["zone"]): float(row["seconds"]) for row in zone_rows}
        aerobic = effect_row["aerobic"] if effect_row else None
        anaerobic = effect_row["anaerobic"] if effect_row else None
        return (
            zones,
            aerobic,
            anaerobic,
            int(coverage_row["detail_count"]) if coverage_row else 0,
            int(coverage_row["effect_count"]) if coverage_row else 0,
            int(coverage_row["hr_count"]) if coverage_row else 0,
        )

    def recovery_rows(self, start_date: str, end_date: str) -> list[sqlite3.Row]:
        with self.connect() as connection:
            # Bound each branch by the primary key so only the requested window is read,
            # instead of unioning every cached date before filtering.
            return connection.execute(
                "WITH dates AS ("
                "SELECT date FROM daily_metrics WHERE date BETWEEN :start AND :end "
                "UNION SELECT date FROM sleep WHERE date BETWEEN :start AND :end "
                "UNION SELECT date FROM hrv WHERE date BETWEEN :start AND :end) "
                "SELECT dates.date,d.resting_hr_bpm,d.training_readiness,d.recovery_time_minutes,"
                "d.body_battery_charged,d.body_battery_drained,"
                "s.sleep_score,s.average_hr_bpm,s.skin_temperature_deviation_c,"
                "s.body_battery_change,h.nightly_avg_ms,h.last_night_avg_ms,h.weekly_avg_ms "
                "FROM dates "
                "LEFT JOIN daily_metrics d ON d.date=dates.date "
                "LEFT JOIN sleep s ON s.date=dates.date LEFT JOIN hrv h ON h.date=dates.date "
                "ORDER BY dates.date",
                {"start": start_date, "end": end_date},
            ).fetchall()

    def put_body_composition(
        self, items: list[BodyCompositionEntry], *, now: datetime | None = None
    ) -> tuple[int, int]:
        inserted = updated = 0
        stamp = _timestamp(now)
        # One transaction for the whole batch rather than a commit per weigh-in.
        with self.connect() as connection:
            for item in items:
                if item.timestamp is None:
                    continue
                created = self._upsert(
                    "body_composition",
                    "timestamp",
                    {**item.model_dump(), "fetched_at": stamp},
                    connection,
                )
                inserted += int(created)
                updated += int(not created)
        return inserted, updated

    def get_body_composition(self, start_date: str, end_date: str) -> list[BodyCompositionEntry]:
        with self.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM body_composition WHERE substr(timestamp,1,10) BETWEEN ? AND ? "
                "ORDER BY timestamp",
                (start_date, end_date),
            ).fetchall()
        return [BodyCompositionEntry(**dict(row)) for row in rows]

    def put_cycle(self, item: CycleSummary, *, now: datetime | None = None) -> bool:
        # ``availability`` carries the "Garmin has no cycle data here" and "this field is a
        # garmin-owl derivation" notices.  Persist the source status so a cache hit cannot
        # present an empty row as if Garmin had simply returned nothing of interest.
        return self._upsert(
            "cycle_metrics",
            "date",
            {
                **item.model_dump(exclude={"availability"}),
                "data_status": next(
                    (notice.status for notice in item.availability if notice.field == "cycle"),
                    "available",
                ),
                "fetched_at": _timestamp(now),
            },
        )

    @_discard_unreadable("cycle_metrics", "date")
    def get_cycle(self, cdate: str) -> CycleSummary | None:
        row = self._row("cycle_metrics", "date", cdate)
        if not row:
            return None
        data = dict(row)
        status = str(data.pop("data_status") or "available")
        # The derived fertile-window notices are rebuilt from the stored dates so a cache hit
        # discloses the same garmin-owl calculations as the original read.
        return CycleSummary(
            **data,
            availability=[
                *cycle_derived_notices(data["fertile_window_start"], data["fertile_window_end"]),
                *cycle_notices(status, cdate),
            ],
        )

    def series_fetched(self, source: str, start: str, end: str) -> dict[str, datetime]:
        """When each day of ``source`` was last read by a range read, including empty days."""
        with self.connect() as connection:
            rows = connection.execute(
                "SELECT date, min(fetched_at) FROM daily_series "
                "WHERE source=? AND date BETWEEN ? AND ? GROUP BY date",
                (source, start, end),
            ).fetchall()
        return {str(row[0]): datetime.fromisoformat(row[1]) for row in rows}

    def put_series(
        self,
        source: str,
        metrics: tuple[str, ...],
        values: Mapping[str, Mapping[str, float | None]],
        *,
        now: datetime | None = None,
    ) -> None:
        """Store one successful read of ``source`` for every day in ``values``.

        A day Garmin returned nothing for is stored with NULL values, which records that it was
        read and found empty (not that it was never read) until the day's freshness lapses.
        """
        stamp = _timestamp(now)
        with self.connect() as connection:
            connection.executemany(
                "INSERT INTO daily_series(date,metric,source,value,fetched_at) VALUES(?,?,?,?,?) "
                "ON CONFLICT(date,metric) DO UPDATE SET source=excluded.source, "
                "value=excluded.value, fetched_at=excluded.fetched_at",
                [
                    (cdate, metric, source, day.get(metric), stamp)
                    for cdate, day in values.items()
                    for metric in metrics
                ],
            )

    def get_series(
        self, start: str, end: str, metrics: tuple[str, ...]
    ) -> dict[str, dict[str, float]]:
        """Stored non-null values per day for the requested metrics."""
        if not metrics:
            return {}
        placeholders = ",".join("?" for _ in metrics)
        with self.connect() as connection:
            rows = connection.execute(
                f"SELECT date, metric, value FROM daily_series WHERE date BETWEEN ? AND ? "
                f"AND metric IN ({placeholders}) AND value IS NOT NULL",
                (start, end, *metrics),
            ).fetchall()
        result: dict[str, dict[str, float]] = {}
        for row in rows:
            result.setdefault(str(row[0]), {})[str(row[1])] = float(row[2])
        return result

    def get_metadata(self, key: str, *, max_age: timedelta) -> str | None:
        """A cached account-level answer, if it is younger than ``max_age``."""
        row = self._row("metadata_cache", "key", key)
        if row is None:
            return None
        if utc_now() - datetime.fromisoformat(row["fetched_at"]) > max_age:
            return None
        return str(row["payload"])

    def put_metadata(self, key: str, payload: str, *, now: datetime | None = None) -> None:
        self._upsert(
            "metadata_cache",
            "key",
            {"key": key, "payload": payload, "fetched_at": _timestamp(now)},
        )

    def put_activity_samples(self, item: ActivitySamples, *, now: datetime | None = None) -> None:
        """Store one activity's location-free samples, replacing any earlier copy."""
        series = item.series
        start = item.start_time
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "DELETE FROM activity_samples WHERE activity_id=?", (item.activity_id,)
            )
            self._upsert(
                "activity_sample_sets",
                "activity_id",
                {
                    "activity_id": item.activity_id,
                    "start_time": start,
                    "activity_type": item.activity_type,
                    "date": start[:10] if start and len(start) >= 10 else None,
                    "cadence_unit": series.cadence_unit,
                    "garmin_total_samples": series.garmin_total_samples,
                    "fetched_at": _timestamp(now),
                },
                connection,
            )
            connection.executemany(
                "INSERT INTO activity_samples(activity_id,sample_index,elapsed_s,timer_s,moving_s,"
                f"{','.join(CHANNELS)}) VALUES(?,?,?,?,?,{','.join('?' for _ in CHANNELS)})",
                [
                    (
                        item.activity_id,
                        index,
                        series.elapsed_s[index],
                        series.timer_s[index],
                        series.moving_s[index],
                        *(series.channels[channel][index] for channel in CHANNELS),
                    )
                    for index in range(series.sample_count())
                ],
            )

    @_discard_unreadable("activity_sample_sets", "activity_id")
    def get_activity_samples(
        self, activity_id: int, *, now: datetime | None = None
    ) -> ActivitySamples | None:
        """Cached samples, or None when absent or captured before the activity's day settled."""
        with self.connect() as connection:
            meta = connection.execute(
                "SELECT * FROM activity_sample_sets WHERE activity_id=?", (activity_id,)
            ).fetchone()
            if meta is None:
                return None
            fetched = datetime.fromisoformat(meta["fetched_at"])
            current = now or datetime.now().astimezone()
            day = date.fromisoformat(meta["date"]) if meta["date"] else fetched.date()
            if not self.is_current(day, fetched, current):
                return None
            rows = connection.execute(
                "SELECT * FROM activity_samples WHERE activity_id=? ORDER BY sample_index",
                (activity_id,),
            ).fetchall()
        if not rows:
            raise ValueError("sample set without samples")
        return ActivitySamples(
            activity_id=activity_id,
            start_time=meta["start_time"],
            activity_type=meta["activity_type"],
            series=ChartSeries(
                elapsed_s=[float(row["elapsed_s"]) for row in rows],
                timer_s=[row["timer_s"] for row in rows],
                moving_s=[row["moving_s"] for row in rows],
                channels={channel: [row[channel] for row in rows] for channel in CHANNELS},
                cadence_unit=meta["cadence_unit"],
                garmin_total_samples=meta["garmin_total_samples"],
            ),
        )

    def cached_readiness_dates(self) -> tuple[str | None, str | None]:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT min(date), max(date) FROM daily_metrics "
                "WHERE training_readiness IS NOT NULL"
            ).fetchone()
        return (row[0], row[1]) if row else (None, None)

    def _row(self, table: str, key: str, value: Any) -> sqlite3.Row | None:
        with self.connect() as connection:
            return cast(
                sqlite3.Row | None,
                connection.execute(f"SELECT * FROM {table} WHERE {key} = ?", (value,)).fetchone(),
            )

    def info(self) -> CacheInfo:
        tables = (
            "daily_metrics",
            "sleep",
            "hrv",
            "training_status",
            "activities",
            "activity_laps",
            "activity_hr_zones",
            "activity_power_zones",
            "body_composition",
            "cycle_metrics",
            "body_battery",
            "stress",
            "daily_series",
            "activity_sample_sets",
            "activity_samples",
        )
        with self.connect() as connection:
            counts = {
                table: int(connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0])
                for table in tables
            }
            dates = connection.execute("SELECT min(date),max(date) FROM daily_metrics").fetchone()
        return CacheInfo(
            path=str(self.path),
            schema_version=SCHEMA_VERSION,
            size_bytes=self.path.stat().st_size if self.path.exists() else 0,
            first_date=dates[0] if dates else None,
            last_date=dates[1] if dates else None,
            table_rows=counts,
        )

    def clear(self, *, vacuum: bool = False) -> None:
        tables = (
            "activity_laps",
            "activity_hr_zones",
            "activity_power_zones",
            "activity_hr_zone_floors",
            "activities",
            "daily_metrics",
            "sleep",
            "hrv",
            "training_status",
            "body_composition",
            "sync_state",
            "cycle_metrics",
            "body_battery",
            "stress",
            "daily_series",
            "metadata_cache",
            "activity_samples",
            "activity_sample_sets",
        )
        with self.connect() as connection:
            for table in tables:
                connection.execute(f"DELETE FROM {table}")
        if vacuum:
            # VACUUM must run after the deletion transaction has committed.
            with self.connect() as connection:
                connection.execute("VACUUM")
