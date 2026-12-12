"""FastAPI application: health and the Inngest serve endpoint."""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from typing import Annotated, Any, Literal, Protocol, TypedDict
from urllib.parse import urlsplit

import httpx
import inngest.fast_api
from fastapi import Depends, FastAPI, HTTPException, Query
from pydantic import AfterValidator, BaseModel, HttpUrl
from sqlalchemy.ext.asyncio import AsyncSession

from living_kb.config import settings
from living_kb.db import get_session
from living_kb.events import PUBLICATION_ADDED
from living_kb.health import HealthResponse, Probe, build_health
from living_kb.inngest_app import InngestEventIdSender, LazyEmbedder, inngest_client
from living_kb.inngest_app import functions as inngest_functions
from living_kb.inngest_app import publications as registry_publications
from living_kb.jobs import (
    InngestRunStatusClient,
    RunStatusClient,
    read_job_progress,
)
from living_kb.logging import configure_logging
from living_kb.retrieval import SearchResult, record_query_cost, search_dense, search_sparse
from living_kb.sources.embedder import EmbeddedTexts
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


class JobResponse(BaseModel):
    event_id: str
    kind: str
    status: str
    total: int
    done: int
    run_status: str | None
    failures: list[Any]
    trace_url: str


class EventSender(Protocol):
    async def __call__(self, name: str, data: dict[str, Any]) -> str: ...


async def get_event_sender() -> EventSender:
    """Send one Inngest event and return its id."""
    return InngestEventIdSender()


def get_publications() -> Sequence[Publication]:
    """Use the same reviewed allowlist that the discovery pipeline uses."""
    return registry_publications


def get_run_status_client() -> RunStatusClient:
    """Use Inngest's event-runs endpoint for live orchestrator status."""
    return InngestRunStatusClient()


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


@app.get("/jobs/{event_id}", response_model=JobResponse)
async def job_progress(
    event_id: str,
    session: AsyncSession = Depends(get_session),  # noqa: B008
    run_status_client: RunStatusClient = Depends(get_run_status_client),  # noqa: B008
) -> JobResponse:
    """Merge read-repaired database progress with the triggering Inngest run."""
    try:
        run = await run_status_client(event_id)
    except Exception as exc:
        raise HTTPException(status_code=502, detail="Inngest run status unavailable") from exc

    job = await read_job_progress(session, event_id)
    if job is None:
        if run is None:
            raise HTTPException(status_code=404, detail="job not found")
        job = {
            "kind": "discovery",
            "status": "completed" if run["status"] == "Completed" else "pending",
            "total": 0,
            "done": 0,
        }

    failures = [run.get("output")] if run is not None and run["status"] == "Failed" else []
    return JobResponse(
        event_id=event_id,
        **job,
        run_status=run["status"] if run is not None else None,
        failures=failures,
        trace_url=f"{settings.inngest_base_url}/runs?event_id={event_id}",
    )


@app.get("/health", response_model=HealthResponse)
async def health(
    session: AsyncSession = Depends(get_session),  # noqa: B008
    probe: Probe = Depends(get_probe),  # noqa: B008
) -> HealthResponse:
    """Report dependencies and table counts without raising on outages."""
    return await build_health(session, probe)


class QueryEmbedder(Protocol):
    async def __call__(self, texts: list[str]) -> EmbeddedTexts: ...


class SearchResponse(TypedDict):
    mode: Literal["sparse", "dense"]
    results: list[SearchResult]


def _nonblank(query: str) -> str:
    if not query.strip():
        raise ValueError("query must not be blank")
    return query


SEARCH_MIN_QUERY_CHARS = 1
SEARCH_DEFAULT_LIMIT = 5
SEARCH_MIN_LIMIT = 1
SEARCH_MAX_LIMIT = 25

SearchMode = Literal["sparse", "dense"]
SearchQuery = Annotated[
    str,
    Query(
        min_length=SEARCH_MIN_QUERY_CHARS,
        max_length=settings.search_max_query_chars,
    ),
    AfterValidator(_nonblank),
]
SearchLimit = Annotated[
    int,
    Query(ge=SEARCH_MIN_LIMIT, le=SEARCH_MAX_LIMIT),
]


async def get_query_embedder() -> QueryEmbedder:
    """Use the same lazy OpenAI embedder port as the ingest pipeline."""
    return LazyEmbedder()


@app.get("/search")
async def search(
    q: SearchQuery,
    mode: SearchMode = "sparse",
    limit: SearchLimit = SEARCH_DEFAULT_LIMIT,
    session: AsyncSession = Depends(get_session),  # noqa: B008
    embedder: QueryEmbedder = Depends(get_query_embedder),  # noqa: B008
) -> SearchResponse:
    """Return passages ranked by full-text ranking or cosine similarity, best first."""
    if mode == "sparse":
        return {"mode": mode, "results": await search_sparse(session, q, limit)}

    try:
        embedded = await embedder([q])
    except Exception as exc:
        raise HTTPException(status_code=503, detail="embedding provider unavailable") from exc
    await record_query_cost(session, embedded["usage"])
    vector = embedded["vectors"][0]
    results = await search_dense(session, vector, limit)
    return {"mode": mode, "results": results}
