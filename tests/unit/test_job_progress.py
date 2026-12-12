from __future__ import annotations

import asyncio

import httpx
import pytest

from living_kb.config import settings
from living_kb.jobs import InngestRunStatusClient


def test_the_production_client_reads_the_event_runs_api(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "data": [
                    {"status": "Failed", "output": {"error": "boom"}},
                    {"status": "Running"},
                ]
            },
        )

    monkeypatch.setattr(settings, "inngest_base_url", "http://inngest.test/")
    monkeypatch.setattr(settings, "inngest_signing_key", "signing-key-test")
    client = InngestRunStatusClient(transport=httpx.MockTransport(handler))

    run = asyncio.run(client("01KJOB/PROGRESS"))

    assert run == {"status": "Failed", "output": {"error": "boom"}}
    assert len(requests) == 1
    assert requests[0].url.raw_path == b"/v1/events/01KJOB%2FPROGRESS/runs"
    assert requests[0].headers["Authorization"] == "Bearer signing-key-test"


def test_the_production_client_returns_none_when_the_event_has_no_runs() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": []})

    client = InngestRunStatusClient(transport=httpx.MockTransport(handler))

    assert asyncio.run(client("unknown")) is None


def test_the_production_client_raises_for_an_inngest_api_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": "unavailable"})

    client = InngestRunStatusClient(transport=httpx.MockTransport(handler))

    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(client("01KJOBPROGRESS"))
