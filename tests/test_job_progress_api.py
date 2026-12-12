"""API contract for GET /jobs/{event_id} (#12), with real Postgres and fake Inngest."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from living_kb.api import app, get_run_status_client
from living_kb.config import settings

SessionFactory = async_sessionmaker[AsyncSession]
EVENT_ID = "01KJOBPROGRESS"


class FakeRunStatusClient:
    def __init__(self) -> None:
        self.runs: dict[str, dict[str, Any]] = {}
        self.calls: list[str] = []

    async def __call__(self, event_id: str) -> dict[str, Any] | None:
        self.calls.append(event_id)
        return self.runs.get(event_id)


@pytest.fixture
def run_status(clean_db: None) -> Iterator[FakeRunStatusClient]:
    fake = FakeRunStatusClient()
    app.dependency_overrides[get_run_status_client] = lambda: fake
    yield fake
    app.dependency_overrides.pop(get_run_status_client, None)


async def _seed_job(
    session_factory: SessionFactory,
    *,
    event_id: str = EVENT_ID,
    total: int = 3,
    stored_articles: int = 0,
) -> None:
    async with session_factory() as session:
        publication_id = await session.scalar(
            text(
                "INSERT INTO publications (slug, name, feed_url, homepage) VALUES "
                "('example', 'Example', 'https://www.example.com/feed', "
                "'https://www.example.com') RETURNING id"
            )
        )
        await session.execute(
            text(
                "INSERT INTO jobs (event_id, kind, status, total, done, publication_id) "
                "VALUES (:event_id, 'discovery', 'pending', :total, 0, :publication_id)"
            ),
            {"event_id": event_id, "total": total, "publication_id": publication_id},
        )
        for index in range(stored_articles):
            await session.execute(
                text(
                    "INSERT INTO articles (canonical_id, publication_id, url, status) "
                    "VALUES (:canonical_id, :publication_id, :url, 'ingested')"
                ),
                {
                    "canonical_id": f"pub:example:post-{index}",
                    "publication_id": publication_id,
                    "url": f"https://www.example.com/p/post-{index}",
                },
            )
        await session.commit()


@pytest.mark.integration
def test_a_pending_job_reports_no_stored_articles_and_the_running_run(
    run_status: FakeRunStatusClient, session_factory: SessionFactory
) -> None:
    asyncio.run(_seed_job(session_factory))
    run_status.runs[EVENT_ID] = {"status": "Running"}

    with TestClient(app) as client:
        response = client.get(f"/jobs/{EVENT_ID}")

    assert response.status_code == 200
    assert response.json() == {
        "event_id": EVENT_ID,
        "kind": "discovery",
        "status": "pending",
        "total": 3,
        "done": 0,
        "run_status": "Running",
        "failures": [],
        "trace_url": f"{settings.inngest_base_url}/runs?event_id={EVENT_ID}",
    }
    assert run_status.calls == [EVENT_ID]


async def _stored_progress(session_factory: SessionFactory) -> tuple[str, int]:
    async with session_factory() as session:
        row = (
            await session.execute(
                text("SELECT status, done FROM jobs WHERE event_id = :event_id"),
                {"event_id": EVENT_ID},
            )
        ).one()
    return row.status, row.done


@pytest.mark.integration
def test_a_partial_job_counts_and_persists_stored_articles(
    run_status: FakeRunStatusClient, session_factory: SessionFactory
) -> None:
    asyncio.run(_seed_job(session_factory, stored_articles=1))
    run_status.runs[EVENT_ID] = {"status": "Running"}

    with TestClient(app) as client:
        response = client.get(f"/jobs/{EVENT_ID}")

    assert response.status_code == 200
    assert response.json()["status"] == "pending"
    assert response.json()["done"] == 1
    assert asyncio.run(_stored_progress(session_factory)) == ("pending", 1)


@pytest.mark.integration
def test_a_completed_job_caps_and_persists_progress_at_total(
    run_status: FakeRunStatusClient, session_factory: SessionFactory
) -> None:
    asyncio.run(_seed_job(session_factory, total=3, stored_articles=5))
    run_status.runs[EVENT_ID] = {"status": "Completed", "output": {"emitted": 3}}

    with TestClient(app) as client:
        response = client.get(f"/jobs/{EVENT_ID}")

    assert response.status_code == 200
    assert response.json()["status"] == "completed"
    assert response.json()["done"] == 3
    assert response.json()["run_status"] == "Completed"
    assert response.json()["failures"] == []
    assert asyncio.run(_stored_progress(session_factory)) == ("completed", 3)


@pytest.mark.integration
def test_a_failed_run_includes_its_output_without_changing_derived_progress(
    run_status: FakeRunStatusClient, session_factory: SessionFactory
) -> None:
    asyncio.run(_seed_job(session_factory, stored_articles=2))
    output = {"error": {"name": "FetchError", "message": "feed unavailable"}}
    run_status.runs[EVENT_ID] = {"status": "Failed", "output": output}

    with TestClient(app) as client:
        response = client.get(f"/jobs/{EVENT_ID}")

    assert response.status_code == 200
    assert response.json()["status"] == "pending"
    assert response.json()["done"] == 2
    assert response.json()["run_status"] == "Failed"
    assert response.json()["failures"] == [output]


@pytest.mark.integration
def test_an_event_unknown_to_postgres_and_inngest_is_not_found(
    run_status: FakeRunStatusClient,
) -> None:
    with TestClient(app) as client:
        response = client.get(f"/jobs/{EVENT_ID}")

    assert response.status_code == 404
    assert run_status.calls == [EVENT_ID]


@pytest.mark.integration
def test_an_event_known_only_to_inngest_still_returns_run_status(
    run_status: FakeRunStatusClient,
) -> None:
    run_status.runs[EVENT_ID] = {"status": "Completed", "output": {"emitted": 0}}

    with TestClient(app) as client:
        response = client.get(f"/jobs/{EVENT_ID}")

    assert response.status_code == 200
    assert response.json() == {
        "event_id": EVENT_ID,
        "kind": "discovery",
        "status": "completed",
        "total": 0,
        "done": 0,
        "run_status": "Completed",
        "failures": [],
        "trace_url": f"{settings.inngest_base_url}/runs?event_id={EVENT_ID}",
    }


class FailingRunStatusClient:
    async def __call__(self, event_id: str) -> dict[str, Any] | None:
        raise ConnectionError("Inngest unavailable")


@pytest.mark.integration
def test_an_inngest_api_error_is_a_bad_gateway(
    run_status: FakeRunStatusClient, session_factory: SessionFactory
) -> None:
    asyncio.run(_seed_job(session_factory))
    app.dependency_overrides[get_run_status_client] = lambda: FailingRunStatusClient()

    with TestClient(app) as client:
        response = client.get(f"/jobs/{EVENT_ID}")

    assert response.status_code == 502
