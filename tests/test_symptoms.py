"""Symptoms in the lifestyle log: reads, and preview-then-commit writes. Garmin is faked."""

from __future__ import annotations

import json
import stat
from datetime import date, timedelta
from typing import Any

import anyio
import pytest
from garminconnect import GarminConnectConnectionError, GarminConnectTooManyRequestsError
from mcp import Client

import garmin_owl.server as server
from garmin_owl.client import GarminDataClient, GarminOwlError
from garmin_owl.symptoms import symptom_log_path
from garmin_owl.tools import GarminTools

TODAY = date.today().isoformat()
MEALS, MIGRAINES, ALLERGY, HEADACHE = 4, 38, 31, 900


class SymptomGarmin:
    def __init__(self) -> None:
        self.items = {
            MEALS: ["Healthy Meals", "LIFESTYLE", "NONE"],
            MIGRAINES: ["Migraines", "LIFE_STATUS", "NONE"],
            ALLERGY: ["Allergy Symptoms", "LIFE_STATUS", "NONE"],
            HEADACHE: ["Headache", "CUSTOM", "QUANTITY"],
        }
        self.tracked = {MEALS, MIGRAINES, HEADACHE}
        self.logs: dict[tuple[int, str], tuple[str, int | None]] = {}
        self.calls: list[tuple[Any, ...]] = []
        self.applies = True
        self.errors: dict[str, Exception] = {}
        self.audit_at_write: list[str] = []

    def _raw(self, item_id: int) -> dict[str, Any]:
        name, category, kind = self.items[item_id]
        return {
            "behaviourId": item_id,
            "name": name,
            "category": category,
            "measurementType": kind,
        }

    def _read(self, *call: Any) -> None:
        self.calls.append(call)
        if call[0] in self.errors:
            raise self.errors[call[0]]

    def get_lifestyle_behaviors(self, cdate: str) -> list[dict[str, Any]]:
        self._read("behaviors", cdate)
        return [{**self._raw(i), "tracked": i in self.tracked} for i in self.items]

    def get_lifestyle_logging_data(self, cdate: str) -> dict[str, Any]:
        self._read("day", cdate)
        rows = []
        for item_id in self.tracked:
            row = self._raw(item_id)
            if (item_id, cdate) in self.logs:
                status, amount = self.logs[item_id, cdate]
                row["logStatus"] = status
                if amount is not None:
                    row["details"] = [{"amount": amount}]
            rows.append(row)
        week = [(date.fromisoformat(cdate) - timedelta(days=back)).isoformat() for back in range(7)]
        counts = [
            {"calendarDate": d, "completedTracking": sum(day == d for _, day in self.logs)}
            for d in week
        ]
        return {"calendarDate": cdate, "dailyLogsReport": rows, "completionStats": counts}

    def _write(self, *call: Any) -> bool:
        self.calls.append(call)
        self.audit_at_write.append(audit()[-1]["result"])
        return self.applies

    def _answer(self, name: str) -> None:
        if name in self.errors:
            raise self.errors[name]

    def log_lifestyle_behavior(
        self, behavior_id: int, cdate: str, logged: bool = True, amount: int | None = None
    ) -> None:
        if self._write("log", behavior_id, cdate, logged, amount):
            self.logs[behavior_id, cdate] = ("YES" if logged else "NO", amount)
        self._answer("log")

    def create_lifestyle_behaviors(self, behaviors: list[dict[str, Any]]) -> None:
        if self._write("create", behaviors):
            (item,) = behaviors
            self.items[901] = [item["name"], "CUSTOM", item["measurement_type"]]
        self._answer("create")

    def set_tracked_lifestyle_behaviors(
        self, behavior_ids: list[int], cdate: str | None = None
    ) -> None:
        if self._write("track", behavior_ids, cdate):
            self.tracked = set(behavior_ids)
        self._answer("track")

    @property
    def writes(self) -> list[tuple[Any, ...]]:
        return [call for call in self.calls if call[0] in ("log", "create", "track")]


def audit() -> list[dict[str, Any]]:
    path = symptom_log_path()
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def make(fake: SymptomGarmin) -> GarminTools:
    return GarminTools(GarminDataClient(fake))  # type: ignore[arg-type]


def entry_token(tools: GarminTools, *args: Any) -> str:
    return str(tools.preview_symptom_entry(*args)["confirmation_token"])


def item_token(tools: GarminTools, *args: Any) -> str:
    return str(tools.preview_symptom_item(*args)["confirmation_token"])


# Reads


def test_items_list_only_symptoms() -> None:
    result = make(SymptomGarmin()).get_symptom_items()
    assert [item["name"] for item in result["items"]] == [
        "Migraines",
        "Allergy Symptoms",
        "Headache",
    ]
    assert result["items"][2] == {
        "item_id": HEADACHE,
        "name": "Headache",
        "custom": True,
        "takes_amount": True,
        "tracked": True,
    }


def test_log_skips_only_days_garmin_counts_as_empty_and_leaves_out_other_behaviors() -> None:
    fake = SymptomGarmin()
    fake.logs = {
        (HEADACHE, "2026-10-02"): ("YES", 3),
        (MEALS, "2026-10-02"): ("YES", None),
        (MIGRAINES, "2026-10-05"): ("NO", None),
    }
    result = make(fake).get_symptom_log("2026-10-01", "2026-10-10")
    assert result["entries"] == [
        {
            "date": "2026-10-02",
            "item_id": HEADACHE,
            "name": "Headache",
            "present": True,
            "amount": 3,
        },
        {"date": "2026-10-05", "item_id": MIGRAINES, "name": "Migraines", "present": False},
    ]
    # The 10th vouches for the 4th to 9th, the 5th for the 3rd to 4th, the 2nd for the 1st.
    assert fake.calls == [("day", "2026-10-10"), ("day", "2026-10-05"), ("day", "2026-10-02")]
    assert "availability" not in result


def test_entries_older_than_a_week_are_found() -> None:
    fake = SymptomGarmin()
    fake.logs = {(MIGRAINES, "2026-10-01"): ("YES", None)}
    result = make(fake).get_symptom_log("2026-10-01", "2026-10-31")
    assert [entry["date"] for entry in result["entries"]] == ["2026-10-01"]
    assert len(fake.calls) == 6


@pytest.mark.parametrize(
    ("error", "status", "reads"),
    [
        (GarminConnectTooManyRequestsError("x"), "retrieval_failed_rate_limited", 1),
        (GarminConnectConnectionError("API Error 503"), "retrieval_failed", 3),
    ],
)
def test_unread_days_are_reported_as_unknown(error: Exception, status: str, reads: int) -> None:
    fake = SymptomGarmin()
    fake.errors["day"] = error
    result = make(fake).get_symptom_log("2026-10-01", "2026-10-03")
    (notice,) = result["availability"]
    assert notice["status"] == status
    assert "2026-10-01, 2026-10-02, 2026-10-03" in notice["message"]
    assert len(fake.calls) == reads


def test_log_range_is_bounded() -> None:
    fake = SymptomGarmin()
    with pytest.raises(ValueError, match="31 days"):
        make(fake).get_symptom_log("2026-10-01", "2026-11-01")
    assert fake.calls == []


# Logging an entry


def test_entry_preview_writes_nothing_and_commit_writes_once() -> None:
    fake = SymptomGarmin()
    fake.logs[HEADACHE, TODAY] = ("YES", 2)
    tools = make(fake)
    preview = tools.preview_symptom_entry(HEADACHE, None, True, 3)
    assert preview["current"]["amount"] == 2 and preview["resulting_amount"] == 3
    assert (preview["name"], preview["date"]) == ("Headache", TODAY)
    assert fake.writes == [] and audit() == []

    result = tools.commit_symptom_entry(HEADACHE, TODAY, preview["confirmation_token"], True, 3)
    assert fake.writes == [("log", HEADACHE, TODAY, True, 3)]
    assert result["verified"] is True
    assert (result["previous"]["amount"], result["entry"]["amount"]) == (2, 3)
    assert fake.audit_at_write == ["pending"]
    assert [record["result"] for record in audit()] == ["pending", "success"]
    assert audit()[0]["old"]["amount"] == 2
    assert stat.S_IMODE(symptom_log_path().stat().st_mode) == 0o600


def test_entry_changed_since_the_preview_or_other_inputs_are_refused() -> None:
    fake = SymptomGarmin()
    tools = make(fake)
    token = entry_token(tools, HEADACHE, TODAY, True, 3)
    with pytest.raises(GarminOwlError, match="token does not match"):
        tools.commit_symptom_entry(HEADACHE, TODAY, token, True, 4)
    fake.logs[HEADACHE, TODAY] = ("NO", None)
    with pytest.raises(GarminOwlError, match="token does not match"):
        tools.commit_symptom_entry(HEADACHE, TODAY, token, True, 3)
    assert fake.writes == [] and audit() == []


@pytest.mark.parametrize(
    ("args", "message"),
    [
        ((MEALS, TODAY), "No symptom"),
        ((12345, TODAY), "No symptom"),
        ((ALLERGY, TODAY), "not tracking"),
        ((HEADACHE, TODAY), "needs an amount"),
        ((HEADACHE, TODAY, True, 26), "from 1 to 25"),
        ((HEADACHE, TODAY, False, 3), "only fits"),
        ((MIGRAINES, TODAY, True, 3), "only fits"),
        ((MIGRAINES, (date.today() + timedelta(days=1)).isoformat()), "future"),
    ],
)
def test_unsuitable_entries_are_refused(args: Any, message: str) -> None:
    fake = SymptomGarmin()
    with pytest.raises(GarminOwlError, match=message):
        make(fake).preview_symptom_entry(*args)
    assert fake.writes == []


def test_identical_entry_is_not_written_again() -> None:
    fake = SymptomGarmin()
    tools = make(fake)
    token = entry_token(tools, MIGRAINES, TODAY)
    tools.commit_symptom_entry(MIGRAINES, TODAY, token)
    with pytest.raises(GarminOwlError, match="already holds"):
        tools.commit_symptom_entry(MIGRAINES, TODAY, token)
    assert len(fake.writes) == 1


@pytest.mark.parametrize("applied", [True, False])
def test_unclear_entry_outcome_is_settled_by_read_back(applied: bool) -> None:
    fake = SymptomGarmin()
    tools = make(fake)
    token = entry_token(tools, MIGRAINES, TODAY)
    fake.applies, fake.errors["log"] = applied, GarminConnectConnectionError("API Error 503")
    if applied:
        result = tools.commit_symptom_entry(MIGRAINES, TODAY, token)
        assert result["availability"][0]["status"] == "confirmed_by_read_back"
    else:
        with pytest.raises(GarminOwlError, match="not stored as previewed"):
            tools.commit_symptom_entry(MIGRAINES, TODAY, token)
    assert len(fake.writes) == 1
    assert audit()[-1]["result"] == ("success" if applied else "failure")


def test_refused_entry_and_failed_read_back_are_reported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = SymptomGarmin()
    tools = make(fake)
    token = entry_token(tools, MIGRAINES, TODAY)
    fake.applies = False
    fake.errors["log"] = GarminConnectConnectionError("API Error 400 - secret detail")
    with pytest.raises(GarminOwlError, match="not written") as caught:
        tools.commit_symptom_entry(MIGRAINES, TODAY, token)
    assert "secret" not in str(caught.value) + json.dumps(audit())

    del fake.errors["log"]
    original = fake.log_lifestyle_behavior

    def then_unreadable(*args: Any, **kwargs: Any) -> None:
        original(*args, **kwargs)
        fake.errors["day"] = GarminConnectConnectionError("API Error 503")

    monkeypatch.setattr(fake, "log_lifestyle_behavior", then_unreadable)
    with pytest.raises(GarminOwlError, match="could not be verified"):
        tools.commit_symptom_entry(MIGRAINES, TODAY, token)


def test_unwritable_audit_log_blocks_the_write() -> None:
    fake = SymptomGarmin()
    tools = make(fake)
    token = entry_token(tools, MIGRAINES, TODAY)
    symptom_log_path().mkdir()
    with pytest.raises(GarminOwlError, match="audit log"):
        tools.commit_symptom_entry(MIGRAINES, TODAY, token)
    assert fake.writes == []


# Adding an item


def test_new_item_is_created_and_every_tracked_item_stays_tracked() -> None:
    fake = SymptomGarmin()
    tools = make(fake)
    preview = tools.preview_symptom_item(" 嗓子疼 ", True)
    assert preview["actions"] == ["create", "track"] and "item_id" not in preview
    assert fake.writes == []
    result = tools.commit_symptom_item("嗓子疼", preview["confirmation_token"], True)
    assert fake.writes == [
        ("create", [{"name": "嗓子疼", "measurement_type": "QUANTITY"}]),
        ("track", [MEALS, MIGRAINES, HEADACHE, 901], TODAY),
    ]
    assert result["item"] == {
        "item_id": 901,
        "name": "嗓子疼",
        "custom": True,
        "takes_amount": True,
        "tracked": True,
    }
    assert audit()[0]["tracked_before"] == [MEALS, MIGRAINES, HEADACHE]


def test_existing_untracked_item_is_only_tracked() -> None:
    fake = SymptomGarmin()
    tools = make(fake)
    token = item_token(tools, "allergy symptoms")
    result = tools.commit_symptom_item("allergy symptoms", token)
    assert [call[0] for call in fake.writes] == ["track"]
    assert result["item"]["name"] == "Allergy Symptoms"


@pytest.mark.parametrize(
    ("name", "message"),
    [
        ("headache", "already exists"),
        ("Healthy Meals", "not a symptom"),
        (" ", "printable"),
        ("a\nb", "printable"),
        ("x" * 51, "printable"),
    ],
)
def test_unsuitable_items_are_refused(name: str, message: str) -> None:
    fake = SymptomGarmin()
    with pytest.raises(GarminOwlError, match=message):
        make(fake).preview_symptom_item(name)
    assert fake.writes == []


def test_tracked_list_changed_since_the_preview_is_refused() -> None:
    fake = SymptomGarmin()
    tools = make(fake)
    token = item_token(tools, "Sore throat")
    fake.tracked.add(ALLERGY)
    with pytest.raises(GarminOwlError, match="token does not match"):
        tools.commit_symptom_item("Sore throat", token)
    assert fake.writes == []


@pytest.mark.parametrize("broken", [None, [], [{"behaviourId": 4, "name": "x"}]])
def test_unreadable_item_list_never_leads_to_a_write(
    monkeypatch: pytest.MonkeyPatch, broken: Any
) -> None:
    fake = SymptomGarmin()
    monkeypatch.setattr(fake, "get_lifestyle_behaviors", lambda cdate: broken)
    with pytest.raises(GarminOwlError, match="unreadable"):
        make(fake).preview_symptom_item("Sore throat")


def test_item_created_but_not_tracked_says_so_and_can_be_finished(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = SymptomGarmin()
    tools = make(fake)
    token = item_token(tools, "Sore throat")
    original = fake.set_tracked_lifestyle_behaviors

    def refuse(*args: Any) -> None:
        raise GarminConnectConnectionError("API Error 400")

    monkeypatch.setattr(fake, "set_tracked_lifestyle_behaviors", refuse)
    with pytest.raises(GarminOwlError, match="exists but is not tracked yet"):
        tools.commit_symptom_item("Sore throat", token)
    monkeypatch.setattr(fake, "set_tracked_lifestyle_behaviors", original)
    assert tools.preview_symptom_item("Sore throat")["actions"] == ["track"]


def test_silently_dropped_tracked_item_is_a_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = SymptomGarmin()
    tools = make(fake)
    token = item_token(tools, "Allergy Symptoms")

    def drop(behavior_ids: list[int], cdate: str) -> None:
        fake.tracked = set(behavior_ids) - {MIGRAINES}

    monkeypatch.setattr(fake, "set_tracked_lifestyle_behaviors", drop)
    with pytest.raises(GarminOwlError, match="Not tracked: Migraines"):
        tools.commit_symptom_item("Allergy Symptoms", token)
    assert audit()[-1]["result"] == "failure"


# The real upstream client and the MCP layer


def test_upstream_requests_carry_only_the_intended_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from garminconnect import Garmin

    api = Garmin(retry_attempts=0)
    api.profile_id = 77
    monkeypatch.setattr(api, "_user_tzinfo", lambda: None)
    sent: list[tuple[str, str, Any]] = []
    monkeypatch.setattr(
        api.client, "put", lambda domain, path, **kw: sent.append(("PUT", path, kw["json"]))
    )
    monkeypatch.setattr(
        api.client, "post", lambda domain, path, **kw: sent.append(("POST", path, kw["json"]))
    )
    writer = GarminDataClient(api).symptom_writer()
    writer.log(HEADACHE, "2026-10-02", True, 3)
    writer.create_item("Headache", True)
    writer.track([4, 38], "2026-10-02")
    log, create, track = sent
    assert log[:2] == ("PUT", "/lifestylelogging-service/dailyLog/900/2026-10-02")
    assert log[2].pop("updateTimestamp")
    assert log[2] == {"logStatus": "YES", "details": [{"amount": 3}]}
    assert create == (
        "POST",
        "/lifestylelogging-service/behaviours/batch",
        [{"name": "Headache", "measurementType": "QUANTITY", "sleepRelated": False}],
    )
    assert track == (
        "PUT",
        "/lifestylelogging-service/trackedBehaviours",
        {"trackedBehaviours": [4, 38], "calendarDate": "2026-10-02", "userProfilePk": 77},
    )


def test_end_to_end_flow_over_mcp(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = SymptomGarmin()
    service = make(fake)
    monkeypatch.setattr(server, "get_tools", lambda: service)

    async def check() -> None:
        async with Client(server.mcp) as client:
            for kind, arguments in (
                ("item", {"name": "Sore throat"}),
                ("entry", {"item_id": 901, "date": TODAY}),
            ):
                preview = await client.call_tool(f"preview_symptom_{kind}", arguments)
                assert preview.structured_content is not None, preview
                token = preview.structured_content["confirmation_token"]
                done = await client.call_tool(
                    f"commit_symptom_{kind}", {**arguments, "confirmation_token": token}
                )
                assert done.structured_content is not None, done
                assert done.structured_content["verified"] is True
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}
            for name, tool in tools.items():
                if "_symptom_" in name and not name.startswith("get_"):
                    assert "explicitly confirm" in " ".join((tool.description or "").split())

    anyio.run(check)
    assert fake.logs == {(901, TODAY): ("YES", None)}
