"""FastAPI application: health and the Inngest serve endpoint."""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from typing import Any, Literal, Protocol
from urllib.parse import urlsplit

import httpx
import inngest.fast_api
from fastapi import Depends, FastAPI, HTTPException
from pydantic import BaseModel, HttpUrl
from sqlalchemy.ext.asyncio import AsyncSession

from living_kb.config import settings
from living_kb.db import get_session
from living_kb.events import PUBLICATION_ADDED
from living_kb.health import HealthResponse, Probe, build_health
from living_kb.inngest_app import InngestEventIdSender, inngest_client
from living_kb.inngest_app import functions as inngest_functions
from living_kb.inngest_app import publications as registry_publications
from living_kb.logging import configure_logging
from living_kb.sources.publications import Publication, find_publication

configure_logging()

app = FastAPI(title="living-kb", version="0.1.0")

inngest.fast_api.serve(app, inngest_client, inngest_functions)


async def get_probe() -> AsyncIterator[Probe]:
    """Yield an HTTP client for the Inngest reachability check."""
    async with httpx.AsyncClient(timeout=settings.health_check_timeout_seconds) as client:
        yield client


class PublicationRequest(BaseModel):
    feed_url: HttpUrl
    name: str | None = None


class PublicationResponse(BaseModel):
    event_id: str
    trace_url: str
    status: Literal["queued"] = "queued"


class EventSender(Protocol):
    async def __call__(self, name: str, data: dict[str, Any]) -> str: ...


async def get_event_sender() -> EventSender:
    """Send one Inngest event and return its id."""
    return InngestEventIdSender()


def get_publications() -> Sequence[Publication]:
    """Use the same reviewed allowlist that the discovery pipeline uses."""
    return registry_publications


@app.post("/publications", response_model=PublicationResponse, status_code=202)
async def register_publication(
    request: PublicationRequest,
    sender: EventSender = Depends(get_event_sender),  # noqa: B008
    publications: Sequence[Publication] = Depends(get_publications),  # noqa: B008
) -> PublicationResponse:
    """Queue discovery for an allowlisted feed without making the caller wait for it."""
    feed_url = str(request.feed_url)
    if find_publication(feed_url, publications) is None:
        host = urlsplit(feed_url).hostname or feed_url
        raise HTTPException(
            status_code=422, detail=f"host {host!r} is not in the publications allowlist"
        )

    data: dict[str, Any] = {"feed_url": feed_url}
    if request.name is not None:
        data["name"] = request.name
    event_id = await sender(PUBLICATION_ADDED, data)
    return PublicationResponse(
        event_id=event_id,
        trace_url=f"{settings.inngest_base_url}/runs?event_id={event_id}",
    )


@app.get("/health", response_model=HealthResponse)
async def health(
    session: AsyncSession = Depends(get_session),  # noqa: B008
    probe: Probe = Depends(get_probe),  # noqa: B008
) -> HealthResponse:
    """Report dependencies and table counts without raising on outages."""
    return await build_health(session, probe)
