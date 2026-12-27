"""Symptoms in Garmin's lifestyle log: reads, and two confirmed writes.

Only two groups of Garmin's lifestyle behaviors count as symptoms here: Garmin's own "life
status" items (illness, injury, migraines, allergies, ...) and the user's custom items. Every
other behavior is neither returned nor writable.

Both writes follow ``notes.py``: preview, token check against a fresh read, audit record, one
request per change, read-back.
"""

from __future__ import annotations

import hashlib
import json
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, NoReturn

from .client import (
    GarminDataClient,
    GarminOwlError,
    GarminOwlRateLimitError,
    GarminOwlResponseError,
)
from .models import (
    AvailabilityNotice,
    SymptomEntry,
    SymptomItem,
    SymptomItemCommit,
    SymptomItemList,
    SymptomItemPreview,
    SymptomLog,
    SymptomLogCommit,
    SymptomLogPreview,
)
from .notes import NOT_WRITTEN, append_audit_record, notes_log_path

# Bounds one call to at most 31 Garmin requests.
MAX_LOG_DAYS = 31
# Garmin accepts whole amounts in this range only.
MIN_AMOUNT, MAX_AMOUNT = 1, 25
MAX_NAME_LENGTH = 50
_CONFIRM = f"{NOT_WRITTEN} Show this preview to the user, and commit only after they confirm it."


class GarminOwlSymptomError(GarminOwlError):
    """A symptom request that was refused, failed, or could not be verified."""


def symptom_log_path() -> Path:
    """The audit log sits next to the activity-note log."""
    return notes_log_path().with_name("symptom-log.jsonl")


def _is_symptom(raw: Mapping[str, Any]) -> bool:
    category = raw.get("category")
    return isinstance(category, str) and (
        category == "LIFE_STATUS" or category.startswith("CUSTOM")
    )


def _behaviors(raw: Any) -> list[Mapping[str, Any]]:
    """Every behavior, or an error: a partly read list must never be written back."""
    if not isinstance(raw, list) or not raw:
        raise GarminOwlResponseError("Garmin returned an unreadable list of lifestyle items.")
    for row in raw:
        if (
            not isinstance(row, Mapping)
            or type(row.get("behaviourId")) is not int
            or not isinstance(row.get("name"), str)
            or not isinstance(row.get("tracked"), bool)
        ):
            raise GarminOwlResponseError("Garmin returned an unreadable lifestyle item.")
    return raw


def _item(raw: Mapping[str, Any]) -> SymptomItem:
    return SymptomItem(
        item_id=raw["behaviourId"],
        name=raw["name"],
        custom=str(raw["category"]).startswith("CUSTOM"),
        takes_amount=raw.get("measurementType") == "QUANTITY",
        tracked=raw["tracked"],
    )


def _entry(raw: Mapping[str, Any], day: str) -> SymptomEntry | None:
    """One logged item; ``None`` when the user has not answered it for that day."""
    status = raw.get("logStatus")
    if status not in ("YES", "NO"):
        return None
    details = raw.get("details")
    amount = None
    if isinstance(details, list) and len(details) == 1 and isinstance(details[0], Mapping):
        value = details[0].get("amount")
        if isinstance(value, int | float) and not isinstance(value, bool):
            amount = value
    return SymptomEntry(
        date=day,
        item_id=raw["behaviourId"],
        name=raw["name"],
        present=status == "YES",
        amount=amount,
    )


def _entries(raw: Any, day: str) -> dict[int, SymptomEntry]:
    """The symptoms logged on one day, by item."""
    rows = raw.get("dailyLogsReport") if isinstance(raw, Mapping) else None
    if rows is None and (raw is None or isinstance(raw, Mapping)):
        return {}
    if not isinstance(rows, list):
        raise GarminOwlResponseError("Garmin returned an unreadable lifestyle log.")
    found: dict[int, SymptomEntry] = {}
    for row in rows:
        if (
            not isinstance(row, Mapping)
            or type(row.get("behaviourId")) is not int
            or not isinstance(row.get("name"), str)
        ):
            raise GarminOwlResponseError("Garmin returned an unreadable lifestyle log.")
        entry = _entry(row, day) if _is_symptom(row) else None
        if entry is not None:
            found[entry.item_id] = entry
    return found


def _empty_days(raw: Any) -> set[str]:
    """Days Garmin explicitly counts zero entries for; a day it does not list stays unknown."""
    rows = raw.get("completionStats") if isinstance(raw, Mapping) else None
    return {
        row["calendarDate"]
        for row in (rows if isinstance(rows, list) else [])
        if isinstance(row, Mapping)
        and isinstance(row.get("calendarDate"), str)
        and row.get("completedTracking") == 0
    }


def _token(*state: Any) -> str:
    return hashlib.sha256(json.dumps(state).encode()).hexdigest()


@dataclass(frozen=True)
class _ItemChange:
    name: str
    takes_amount: bool
    # None: the item does not exist yet and will be created.
    item_id: int | None
    day: str
    tracked: tuple[int, ...]

    @property
    def token(self) -> str:
        return _token(
            "item", self.name, self.takes_amount, self.item_id, self.day, sorted(self.tracked)
        )

    @property
    def actions(self) -> list[str]:
        return (["create"] if self.item_id is None else []) + ["track"]


@dataclass(frozen=True)
class _LogChange:
    item: SymptomItem
    day: str
    present: bool
    amount: int | None
    current: SymptomEntry | None

    @property
    def token(self) -> str:
        before = (self.current.present, self.current.amount) if self.current else None
        return _token("log", self.item.item_id, self.day, self.present, self.amount, before)

    def matches(self, entry: SymptomEntry | None) -> bool:
        return entry is not None and entry.present == self.present and entry.amount == self.amount


class Symptoms:
    def __init__(self, client: GarminDataClient) -> None:
        self._client = client
        # MCP runs tools on worker threads: check-then-write must not interleave.
        self._lock = threading.Lock()

    # Reads

    def items(self) -> dict[str, Any]:
        day = date.today().isoformat()
        items = [_item(raw) for raw in self._behaviors(day) if _is_symptom(raw)]
        return SymptomItemList(date=day, count=len(items), items=items).compact()

    def log(self, start: str, end: str) -> dict[str, Any]:
        """Entries per day, newest week first, skipping days Garmin says have none.

        Each daily read also counts the entries of the six days before it. Garmin's range read of
        those counts is not used: verified live, it silently leaves out all but the last week.
        """
        first = date.fromisoformat(start)
        pending = [
            (date.fromisoformat(end) - timedelta(days=back)).isoformat()
            for back in range((date.fromisoformat(end) - first).days + 1)
        ]
        empty: set[str] = set()
        entries: list[SymptomEntry] = []
        unread: list[str] = []
        limited = False
        for index, day in enumerate(pending):
            if day in empty:
                continue
            try:
                raw = self._client.lifestyle_log(day)
                entries.extend(_entries(raw, day).values())
                empty |= _empty_days(raw)
            except GarminOwlRateLimitError:
                unread.extend(left for left in pending[index:] if left not in empty)
                limited = True
                break
            except GarminOwlError:
                unread.append(day)
        entries.sort(key=lambda entry: (entry.date, entry.item_id))
        unread.sort()
        notices = []
        if unread:
            notices.append(
                AvailabilityNotice(
                    field="entries",
                    status="retrieval_failed_rate_limited" if limited else "retrieval_failed",
                    message=f"Unknown, not symptom-free: could not read {', '.join(unread)}.",
                )
            )
        return SymptomLog(
            start_date=start,
            end_date=end,
            count=len(entries),
            entries=entries,
            availability=notices,
        ).compact()

    def _behaviors(self, day: str) -> list[Mapping[str, Any]]:
        return _behaviors(self._client.lifestyle_behaviors(day))

    def _day(self, day: str) -> dict[int, SymptomEntry]:
        return _entries(self._client.lifestyle_log(day), day)

    # Adding an item: create it if it is new, and track it from today on

    def preview_item(self, name: str, takes_amount: bool) -> dict[str, Any]:
        change = self._item_change(name, takes_amount)
        return SymptomItemPreview(
            name=change.name,
            takes_amount=change.takes_amount,
            item_id=change.item_id,
            tracked_from=change.day,
            actions=change.actions,
            confirmation_token=change.token,
            note=_CONFIRM,
        ).compact()

    def commit_item(self, name: str, takes_amount: bool, confirmation_token: str) -> dict[str, Any]:
        with self._lock:
            change = self._item_change(name, takes_amount)
            self._check(change.token, confirmation_token)
            return self._write_item(change)

    def _item_change(self, name: str, takes_amount: bool) -> _ItemChange:
        name = name.strip()
        if not name or len(name) > MAX_NAME_LENGTH or not name.isprintable():
            raise GarminOwlSymptomError(
                f"name must be 1 to {MAX_NAME_LENGTH} printable characters on one line. "
                f"{NOT_WRITTEN}"
            )
        day = date.today().isoformat()
        rows = self._behaviors(day)
        tracked = tuple(raw["behaviourId"] for raw in rows if raw["tracked"])
        same = [raw for raw in rows if raw["name"].strip().casefold() == name.casefold()]
        if not same:
            return _ItemChange(name, takes_amount, None, day, tracked)
        if not _is_symptom(same[0]):
            raise GarminOwlSymptomError(
                "Garmin already has a lifestyle item with this name that is not a symptom; "
                f"garmin-owl does not change it. {NOT_WRITTEN}"
            )
        item = _item(same[0])
        if item.tracked:
            raise GarminOwlSymptomError(
                f"This item already exists and is tracked (item_id {item.item_id}). Use "
                f"preview_symptom_entry to log it. {NOT_WRITTEN}"
            )
        return _ItemChange(item.name, item.takes_amount, item.item_id, day, tracked)

    def _write_item(self, change: _ItemChange) -> dict[str, Any]:
        record = {
            "kind": "item",
            "name": change.name,
            "takes_amount": change.takes_amount,
            "actions": change.actions,
            "date": change.day,
            "tracked_before": list(change.tracked),
        }
        self._audit_first(record)
        writer = self._client.symptom_writer()
        item_id = change.item_id
        if item_id is None:
            failure = self._send(
                record, lambda: writer.create_item(change.name, change.takes_amount)
            )
            created = [
                raw
                for raw in self._read_back(record, lambda: self._behaviors(change.day))
                if raw["name"] == change.name and str(raw.get("category")).startswith("CUSTOM")
            ]
            if not created:
                self._fail(record, failure, "The item was not created.")
            item_id = created[0]["behaviourId"]

        wanted = {*change.tracked, item_id}
        existing = (
            ""
            if change.item_id is not None
            else (" The new item exists but is not tracked yet; preview it again to finish.")
        )
        failure = self._send(
            record, lambda: writer.track(sorted(wanted), change.day), refused=existing
        )
        rows = self._read_back(record, lambda: self._behaviors(change.day))
        now = {raw["behaviourId"] for raw in rows if raw["tracked"]}
        if now != wanted:
            missing = sorted(raw["name"] for raw in rows if raw["behaviourId"] in wanted - now)
            self._fail(
                record,
                failure,
                "Garmin's list of tracked items is not as previewed."
                + (f" Not tracked: {', '.join(missing)}." if missing else "")
                + " Check Lifestyle Logging in Garmin Connect.",
            )
        item = next(_item(raw) for raw in rows if raw["behaviourId"] == item_id)
        return SymptomItemCommit(
            item=item, verified=True, availability=self._finish(record, failure)
        ).compact()

    # Logging one item on one day

    def preview_entry(
        self, item_id: int, day: str, present: bool, amount: int | None
    ) -> dict[str, Any]:
        change = self._log_change(item_id, day, present, amount)
        return SymptomLogPreview(
            item_id=change.item.item_id,
            name=change.item.name,
            date=change.day,
            current=change.current,
            resulting_present=change.present,
            resulting_amount=change.amount,
            confirmation_token=change.token,
            note=_CONFIRM,
        ).compact()

    def commit_entry(
        self,
        item_id: int,
        day: str,
        present: bool,
        amount: int | None,
        confirmation_token: str,
    ) -> dict[str, Any]:
        with self._lock:
            change = self._log_change(item_id, day, present, amount)
            self._check(change.token, confirmation_token)
            return self._write_entry(change)

    def _log_change(self, item_id: int, day: str, present: bool, amount: int | None) -> _LogChange:
        if day > date.today().isoformat():
            raise GarminOwlSymptomError(f"date must not be in the future. {NOT_WRITTEN}")
        raw = next((raw for raw in self._behaviors(day) if raw["behaviourId"] == item_id), None)
        if raw is None or not _is_symptom(raw):
            raise GarminOwlSymptomError(
                f"No symptom has this item_id; see get_symptom_items. {NOT_WRITTEN}"
            )
        item = _item(raw)
        if not item.tracked:
            raise GarminOwlSymptomError(
                "Garmin was not tracking this item on that date, so an entry would stay "
                "invisible. preview_symptom_item can track it from today on, not for earlier "
                f"days. {NOT_WRITTEN}"
            )
        if amount is not None and (not present or not item.takes_amount):
            raise GarminOwlSymptomError(
                "amount only fits a present symptom whose takes_amount is true. " + NOT_WRITTEN
            )
        if present and item.takes_amount and amount is None:
            raise GarminOwlSymptomError(
                f"This item needs an amount from {MIN_AMOUNT} to {MAX_AMOUNT}; ask the user. "
                f"{NOT_WRITTEN}"
            )
        if amount is not None and not MIN_AMOUNT <= amount <= MAX_AMOUNT:
            raise GarminOwlSymptomError(
                f"amount must be from {MIN_AMOUNT} to {MAX_AMOUNT}. {NOT_WRITTEN}"
            )
        change = _LogChange(item, day, present, amount, self._day(day).get(item_id))
        if change.matches(change.current):
            raise GarminOwlSymptomError(f"Garmin already holds exactly this entry. {NOT_WRITTEN}")
        return change

    def _write_entry(self, change: _LogChange) -> dict[str, Any]:
        item_id, day = change.item.item_id, change.day
        record = {
            "kind": "entry",
            "item_id": item_id,
            "name": change.item.name,
            "date": day,
            "old": change.current.compact() if change.current else None,
            "present": change.present,
            "amount": change.amount,
        }
        self._audit_first(record)
        writer = self._client.symptom_writer()
        failure = self._send(
            record, lambda: writer.log(item_id, day, change.present, change.amount)
        )
        stored = self._read_back(record, lambda: self._day(day)).get(item_id)
        if stored is None or not change.matches(stored):
            self._fail(
                record,
                failure,
                "The entry was not stored as previewed. Garmin now holds: "
                f"{json.dumps(stored.compact() if stored else None, ensure_ascii=False)}.",
            )
        return SymptomLogCommit(
            previous=change.current,
            entry=stored,
            verified=True,
            availability=self._finish(record, failure),
        ).compact()

    # Shared write steps

    @staticmethod
    def _check(expected: str, given: str) -> None:
        if expected != given:
            raise GarminOwlSymptomError(
                "The confirmation token does not match: Garmin's data changed since the preview, "
                "or the inputs differ from it. Preview again and have the user confirm the new "
                f"preview. {NOT_WRITTEN}"
            )

    def _send(
        self, record: dict[str, Any], call: Callable[[], None], refused: str = ""
    ) -> GarminOwlError | None:
        """Send once. A definite refusal raises; an unclear outcome is returned to be settled."""
        try:
            call()
        except GarminOwlError as exc:
            if self._client.is_definite_refusal(exc):
                self._record(record, "failure", str(exc))
                raise GarminOwlSymptomError(
                    f"{exc} This change was not written.{refused}"
                ) from None
            return exc
        except Exception as exc:  # the request may have been sent, so never escape unverified
            return GarminOwlResponseError(f"The update failed ({type(exc).__name__}).")
        return None

    def _read_back[T](self, record: dict[str, Any], read: Callable[[], T]) -> T:
        try:
            return read()
        except GarminOwlError as exc:
            self._record(record, "failure", f"unverified: read-back failed ({type(exc).__name__})")
            raise GarminOwlSymptomError(
                "The update was sent but could not be verified, because reading it back failed. "
                "Check Lifestyle Logging in Garmin Connect before trying again."
            ) from None

    def _fail(self, record: dict[str, Any], failure: GarminOwlError | None, what: str) -> NoReturn:
        self._record(record, "failure", str(failure) if failure else "read-back mismatch")
        raise GarminOwlSymptomError(f"{what} {failure or ''}".strip()) from None

    def _audit_first(self, record: dict[str, Any]) -> None:
        try:
            self._append(record, "pending")
        except OSError as exc:
            raise GarminOwlSymptomError(
                f"The audit log could not be written ({type(exc).__name__}). {NOT_WRITTEN}"
            ) from None

    def _finish(
        self, record: dict[str, Any], failure: GarminOwlError | None
    ) -> list[AvailabilityNotice]:
        notices = []
        if failure is not None:
            notices.append(
                AvailabilityNotice(
                    field="verification",
                    status="confirmed_by_read_back",
                    message="The update request reported an error, but Garmin holds the change.",
                )
            )
        if not self._record(record, "success", str(failure) if failure else None):
            notices.append(
                AvailabilityNotice(
                    field="audit_log",
                    status="result_not_recorded",
                    message="The change was recorded before the write, but not its result.",
                )
            )
        return notices

    def _record(self, record: dict[str, Any], result: str, reason: str | None = None) -> bool:
        try:
            self._append(record, result, reason)
        except OSError:
            return False
        return True

    @staticmethod
    def _append(record: dict[str, Any], result: str, reason: str | None = None) -> None:
        line = {"timestamp": datetime.now(UTC).isoformat(), **record, "result": result}
        if reason is not None:
            line["reason"] = reason
        append_audit_record(symptom_log_path(), line)
