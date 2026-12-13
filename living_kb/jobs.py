"""Job progress read-repair and the Inngest run-status API port."""

from __future__ import annotations

from typing import Any, NotRequired, Protocol, TypedDict, cast
from urllib.parse import quote

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from living_kb.config import settings


class RunStatus(TypedDict):
    status: str
    output: NotRequired[Any]


class RunStatusClient(Protocol):
    async def __call__(self, event_id: str) -> RunStatus | None: ...


class InngestRunStatusClient:
    """Fetch the first run triggered by an event through Inngest's REST API."""

    def __init__(self, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._transport = transport

    async def __call__(self, event_id: str) -> RunStatus | None:
        headers = {}
        if settings.inngest_signing_key is not None:
            headers["Authorization"] = f"Bearer {settings.inngest_signing_key}"
        url = f"{settings.inngest_base_url.rstrip('/')}/v1/events/{quote(event_id, safe='')}/runs"
        async with httpx.AsyncClient(
            timeout=settings.inngest_api_timeout_seconds,
            transport=self._transport,
        ) as client:
            response = await client.get(url, headers=headers)
        response.raise_for_status()

        payload: Any = response.json()
        if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
            raise ValueError("Inngest run-status response has no data list")
        runs = payload["data"]
        if not runs:
            return None
        run = runs[0]
        if not isinstance(run, dict) or not isinstance(run.get("status"), str):
            raise ValueError("Inngest run-status response has no run status")
        return cast("RunStatus", run)


class JobProgress(TypedDict):
    kind: str
    status: str
    total: int
    done: int


async def read_job_progress(session: AsyncSession, event_id: str) -> JobProgress | None:
    """Recount articles written since the job, cap progress and persist it atomically."""
    async with session.begin():
        result = await session.execute(
            text(
                """
                WITH progress AS (
                    SELECT
                        event_id,
                        LEAST(
                            (SELECT count(*) FROM articles
                             WHERE publication_id = jobs.publication_id
                               AND created_at >= jobs.created_at),
                            total
                        ) AS calculated_done
                    FROM jobs
                    WHERE event_id = :event_id
                )
                UPDATE jobs
                SET
                    done = progress.calculated_done,
                    status = CASE
                        WHEN progress.calculated_done >= jobs.total THEN 'completed'
                        ELSE jobs.status
                    END
                FROM progress
                WHERE jobs.event_id = progress.event_id
                RETURNING jobs.kind, jobs.status, jobs.total, jobs.done
                """
            ),
            {"event_id": event_id},
        )
        row = result.mappings().one_or_none()
    if row is None:
        return None
    return {
        "kind": row["kind"],
        "status": row["status"],
        "total": row["total"],
        "done": row["done"],
    }
