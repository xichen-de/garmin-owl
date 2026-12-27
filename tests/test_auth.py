from __future__ import annotations

import base64
import json
import time
from pathlib import Path
from typing import Any, ClassVar

import pytest
import requests
from garminconnect import (
    GarminConnectAuthenticationError,
    GarminConnectConnectionError,
    GarminConnectTooManyRequestsError,
)

import garmin_owl.auth as auth
from garmin_owl.transport import IPv4FirstAdapter


def _token(expiry: float) -> str:
    payload = base64.urlsafe_b64encode(json.dumps({"exp": expiry}).encode()).decode().rstrip("=")
    return f"header.{payload}.signature"


class FakeClient:
    def __init__(self, token: str, *, refresh_fails: bool = False) -> None:
        self.di_token = token
        self.di_refresh_token = "refresh"
        self.di_client_id = "client"
        self.refresh_fails = refresh_fails
        self.loads = 0
        self.refreshes = 0
        self.dumps = 0
        self._api_session = requests.Session()
        self._http_post = lambda url, **kwargs: None

    def load(self, path: str) -> None:
        self.loads += 1

    def dump(self, path: str) -> None:
        self.dumps += 1

    def _refresh_di_token(self) -> None:
        self.refreshes += 1
        if self.refresh_fails:
            raise TimeoutError("private upstream detail")
        self.di_token = _token(time.time() + 3600)

    def _token_expires_soon(self) -> bool:
        return True


class FakeGarmin:
    clients: ClassVar[list[FakeClient]] = []
    token = _token(time.time() + 3600)
    refresh_fails = False
    profile_calls = 0

    def __init__(self, **kwargs: Any) -> None:
        self.client = FakeClient(self.token, refresh_fails=self.refresh_fails)
        self.clients.append(self.client)
        self.display_name: str | None = None
        self.full_name: str | None = None
        self.unit_system: str | None = None

    def connectapi(self, path: str, **kwargs: Any) -> dict[str, str]:
        type(self).profile_calls += 1
        return {"displayName": "cached-user", "fullName": "Private Name"}


@pytest.fixture(autouse=True)
def reset_fake() -> None:
    FakeGarmin.clients = []
    FakeGarmin.token = _token(time.time() + 3600)
    FakeGarmin.refresh_fails = False
    FakeGarmin.profile_calls = 0


def _token_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    store = tmp_path / "tokens"
    store.mkdir()
    (store / "garmin_tokens.json").write_text("{}")
    monkeypatch.setenv("GARMINTOKENS", str(store))
    monkeypatch.setattr(auth, "Garmin", FakeGarmin)
    return store


def test_saved_client_starts_offline_and_removes_the_old_name_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _token_store(tmp_path, monkeypatch)
    legacy = store / auth.LEGACY_SESSION_NAME
    legacy.write_text('{"display_name":"cached-user"}')

    auth.load_saved_client()

    assert not legacy.exists()
    assert (store / "garmin_tokens.json").exists()
    adapter = FakeGarmin.clients[0]._api_session.get_adapter("https://connectapi.garmin.com/")
    assert isinstance(adapter, IPv4FirstAdapter)
    assert FakeGarmin.profile_calls == 0
    assert FakeGarmin.clients[0].refreshes == 0


def test_near_expiry_token_is_refreshed_once_and_persisted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _token_store(tmp_path, monkeypatch)
    FakeGarmin.token = _token(time.time() + 60)

    auth.load_saved_client()

    client = FakeGarmin.clients[0]
    assert client.refreshes == 1
    assert client.dumps == 1


def test_refresh_failure_uses_still_valid_token_without_a_second_proactive_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _token_store(tmp_path, monkeypatch)
    FakeGarmin.token = _token(time.time() + 60)
    FakeGarmin.refresh_fails = True

    auth.load_saved_client()

    client = FakeGarmin.clients[0]
    assert client.refreshes == 1
    assert client._token_expires_soon() is False


def test_expired_token_refresh_failure_is_fast_and_actionable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _token_store(tmp_path, monkeypatch)
    FakeGarmin.token = _token(time.time() - 60)
    FakeGarmin.refresh_fails = True

    with pytest.raises(GarminConnectConnectionError, match="saved token expired"):
        auth.load_saved_client()


@pytest.mark.parametrize(
    ("answer", "logins", "exit_code"),
    [
        (None, 0, None),
        (GarminConnectAuthenticationError("rejected"), 1, None),
        (GarminConnectConnectionError("offline"), 0, 3),
        (GarminConnectTooManyRequestsError("429"), 0, 2),
    ],
)
def test_auth_command_asks_garmin_and_signs_in_only_when_tokens_are_rejected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    answer: Exception | None,
    logins: int,
    exit_code: int | None,
) -> None:
    _token_store(tmp_path, monkeypatch)
    signed_in: list[bool] = []

    def connectapi(self: FakeGarmin, path: str, **kwargs: Any) -> dict[str, str]:
        if answer is not None:
            raise answer
        return {}

    monkeypatch.setattr(FakeGarmin, "connectapi", connectapi)
    monkeypatch.setattr(auth, "login_interactively", lambda: signed_in.append(True))
    if exit_code is None:
        auth.main()
    else:
        with pytest.raises(SystemExit) as stopped:
            auth.main()
        assert stopped.value.code == exit_code
    assert len(signed_in) == logins
