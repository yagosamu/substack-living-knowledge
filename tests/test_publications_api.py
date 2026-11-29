"""Contract tests for POST /publications (#9): the API seam, with the event sender and the
publications registry replaced through FastAPI dependency overrides."""

from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from living_kb.api import app, get_event_sender, get_publications
from living_kb.config import settings
from living_kb.sources.publications import Publication

EXAMPLE = Publication(
    slug="example",
    name="Example Newsletter",
    feed_url="https://www.example.com/feed",
    homepage="https://www.example.com",
)


class RecordingSender:
    def __init__(self) -> None:
        self.sent: list[tuple[str, dict[str, Any]]] = []

    async def __call__(self, name: str, data: dict[str, Any]) -> str:
        self.sent.append((name, data))
        return f"01KEVENT{len(self.sent):04d}"


@pytest.fixture
def sender() -> Iterator[RecordingSender]:
    recording = RecordingSender()
    app.dependency_overrides[get_event_sender] = lambda: recording
    app.dependency_overrides[get_publications] = lambda: [EXAMPLE]
    yield recording
    app.dependency_overrides.clear()


def test_registering_an_allowlisted_feed_queues_discovery_and_returns_at_once(
    sender: RecordingSender,
) -> None:
    with TestClient(app) as client:
        response = client.post(
            "/publications",
            json={"feed_url": "https://www.example.com/feed", "name": "Typed by the operator"},
        )

    assert response.status_code == 202
    body = response.json()
    assert body["status"] == "queued"
    assert body["event_id"] == "01KEVENT0001"
    assert body["trace_url"].startswith(settings.inngest_base_url)
    assert "01KEVENT0001" in body["trace_url"]
    assert sender.sent == [
        (
            "kb/publication.added",
            {"feed_url": "https://www.example.com/feed", "name": "Typed by the operator"},
        )
    ]


@pytest.mark.parametrize(
    "payload",
    [{}, {"feed_url": "not a url"}, {"feed_url": "ftp://www.example.com/feed"}],
    ids=["missing", "not-a-url", "not-http"],
)
def test_an_invalid_feed_url_is_rejected_without_sending(
    sender: RecordingSender, payload: dict[str, object]
) -> None:
    with TestClient(app) as client:
        response = client.post("/publications", json=payload)

    assert response.status_code == 422
    assert sender.sent == []


def test_a_feed_outside_the_allowlist_is_rejected_at_once_without_sending(
    sender: RecordingSender,
) -> None:
    # Immediate operator feedback instead of a "queued" that fails later; the pipeline
    # still checks again (defence in depth).
    with TestClient(app) as client:
        response = client.post("/publications", json={"feed_url": "https://evil.example.io/feed"})

    assert response.status_code == 422
    assert "evil.example.io" in response.text
    assert sender.sent == []
