"""Upstream failures map to distinct, accurate, data-free messages."""

from __future__ import annotations

from typing import Any

import pytest
import requests
from garminconnect import (
    GarminConnectAuthenticationError,
    GarminConnectConnectionError,
    GarminConnectNotFoundError,
    GarminConnectTooManyRequestsError,
)

from garmin_owl.client import (
    GarminDataClient,
    GarminOwlAuthError,
    GarminOwlError,
    GarminOwlMissingDataError,
    GarminOwlNetworkError,
    GarminOwlRateLimitError,
    GarminOwlRequestError,
    GarminOwlResponseError,
    GarminOwlServerError,
)


def _http_error(status: int) -> GarminConnectConnectionError:
    """Mirror upstream: the status is in a fixed message prefix and on ``.response``."""
    response = requests.Response()
    response.status_code = status
    error = GarminConnectConnectionError(
        f"API client error ({status}): body with SECRET-PAYLOAD 71 bpm"
    )
    error.response = response
    return error


def _network_error() -> GarminConnectConnectionError:
    try:
        raise requests.ConnectionError("Failed to resolve connectapi.garmin.com")
    except requests.ConnectionError as cause:
        try:
            raise GarminConnectConnectionError("Connection error: SECRET-PAYLOAD") from cause
        except GarminConnectConnectionError as error:
            return error


class _Failing:
    def __init__(self, error: BaseException) -> None:
        self.error = error

    def get_sleep_data(self, cdate: str) -> Any:
        raise self.error


@pytest.mark.parametrize(
    ("error", "expected", "fragment", "try_later"),
    [
        (_http_error(400), GarminOwlRequestError, "invalid or too large (HTTP 400)", False),
        (_http_error(413), GarminOwlRequestError, "HTTP 413", False),
        (_http_error(503), GarminOwlServerError, "server error (HTTP 503)", True),
        (_network_error(), GarminOwlNetworkError, "Could not reach Garmin Connect", True),
        (
            GarminConnectTooManyRequestsError("Rate limit exceeded"),
            GarminOwlRateLimitError,
            "HTTP 429",
            False,
        ),
        (
            GarminConnectAuthenticationError("Authentication failed"),
            GarminOwlAuthError,
            "garmin-owl-auth",
            False,
        ),
        (GarminConnectNotFoundError("404"), GarminOwlMissingDataError, "no data", False),
        (GarminConnectConnectionError("No data received"), GarminOwlResponseError, "", False),
        (KeyError("payload"), GarminOwlResponseError, "unexpected response shape", False),
    ],
)
def test_upstream_failures_map_to_distinct_messages(
    error: BaseException, expected: type[GarminOwlError], fragment: str, try_later: bool
) -> None:
    client = GarminDataClient(_Failing(error))  # type: ignore[arg-type]
    with pytest.raises(GarminOwlError) as caught:
        client.sleep("2026-10-10")
    assert type(caught.value) is expected
    message = str(caught.value)
    assert fragment in message
    # Only transient failures (network, Garmin 5xx) suggest that the same request may work later.
    assert ("try again later" in message.lower()) is try_later
    assert "71 bpm" not in message and "SECRET-PAYLOAD" not in message
    assert caught.value.__cause__ is None
