"""The six-step durable backfill that registers a publication and announces its new articles."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Protocol, TypedDict
from urllib.parse import urlsplit

from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from living_kb.config import settings
from living_kb.durable import PermanentError, StepRunner
from living_kb.events import (
    ARTICLE_DISCOVERED,
    PUBLICATION_ADDED,
    ArticleDiscovered,
    PublicationAdded,
)
from living_kb.identity import canonical_id
from living_kb.pipelines.ingest import FetchedPage
from living_kb.sources.feed import parse_feed
from living_kb.sources.publications import (
    NotAllowedError,
    Publication,
    assert_allowed,
    find_publication,
)


class FetchFeed(Protocol):
    async def __call__(self, url: str) -> FetchedPage: ...


class SendEvents(Protocol):
    async def __call__(self, events: list[tuple[str, dict[str, Any]]]) -> None: ...


@dataclass(frozen=True)
class DiscoveryPorts:
    fetch_feed: FetchFeed
    send_events: SendEvents
    session_factory: async_sessionmaker[AsyncSession]
    publications: Sequence[Publication]


class PublicationChoice(TypedDict):
    slug: str
    name: str
    feed_url: str
    homepage: str


class FeedEntryPayload(TypedDict):
    title: str
    url: str
    published_at: str


class Candidate(TypedDict):
    canonical_id: str
    title: str
    url: str
    published_at: str


class Selection(TypedDict):
    considered: list[Candidate]
    new: list[Candidate]


def validate_event(event: dict[str, object]) -> PublicationAdded:
    """Validate the boundary before opening any port or asking for a step."""
    try:
        return PublicationAdded.model_validate(event)
    except ValidationError as exc:
        raise PermanentError(f"malformed {PUBLICATION_ADDED} event: {exc}") from exc


def _match_allowlist(feed_url: str, publications: Sequence[Publication]) -> PublicationChoice:
    try:
        publication = assert_allowed(feed_url, publications)
    except (NotAllowedError, ValueError) as exc:
        raise PermanentError(str(exc)) from exc
    return {
        "slug": publication.slug,
        "name": publication.name,
        "feed_url": publication.feed_url,
        "homepage": publication.homepage,
    }


async def _fetch_entries(url: str, fetch_feed: FetchFeed) -> list[FeedEntryPayload]:
    page = await fetch_feed(url)
    try:
        entries = parse_feed(page.html.encode("utf-8"))
    except ValueError as exc:
        raise PermanentError(str(exc)) from exc
    return [
        {
            "title": entry.title,
            "url": entry.url,
            "published_at": entry.published_at.isoformat(),
        }
        for entry in entries
    ]


async def _upsert_publication(
    session_factory: async_sessionmaker[AsyncSession],
    choice: PublicationChoice,
) -> int:
    async with session_factory() as session, session.begin():
        publication_id = await session.scalar(
            text(
                """
                INSERT INTO publications (slug, name, feed_url, homepage)
                VALUES (:slug, :name, :feed_url, :homepage)
                ON CONFLICT (slug) DO UPDATE SET
                    name = EXCLUDED.name,
                    feed_url = EXCLUDED.feed_url,
                    homepage = EXCLUDED.homepage,
                    active = TRUE
                RETURNING id
                """
            ),
            dict(choice),
        )
    if publication_id is None:
        raise RuntimeError("upserting the publication returned no id")
    return int(publication_id)


def _candidate(
    entry: FeedEntryPayload, slug: str, publications: Sequence[Publication]
) -> Candidate | None:
    if not entry["title"]:
        return None
    try:
        article_id = canonical_id(slug, entry["url"])
    except ValueError:
        return None
    publication = find_publication(entry["url"], publications)
    if publication is None or publication.slug != slug:
        return None
    return {
        "canonical_id": article_id,
        "title": entry["title"],
        "url": entry["url"],
        "published_at": entry["published_at"],
    }


def _has_tracking(url: str) -> bool:
    parts = urlsplit(url)
    return bool(parts.query or parts.fragment)


def _dedupe(candidates: list[Candidate]) -> list[Candidate]:
    by_id: dict[str, Candidate] = {}
    for candidate in candidates:
        previous = by_id.get(candidate["canonical_id"])
        if previous is None or (
            _has_tracking(previous["url"]) and not _has_tracking(candidate["url"])
        ):
            by_id[candidate["canonical_id"]] = candidate
    return sorted(by_id.values(), key=lambda item: item["published_at"], reverse=True)


async def _select_new(
    entries: list[FeedEntryPayload],
    slug: str,
    publications: Sequence[Publication],
    session_factory: async_sessionmaker[AsyncSession],
    publication_id: int,
) -> Selection:
    considered = _dedupe(
        [
            candidate
            for entry in entries
            if (candidate := _candidate(entry, slug, publications)) is not None
        ]
    )
    async with session_factory() as session:
        stored = set(
            (
                await session.execute(
                    text("SELECT canonical_id FROM articles WHERE publication_id = :pid"),
                    {"pid": publication_id},
                )
            )
            .scalars()
            .all()
        )
    return {
        "considered": considered,
        "new": [entry for entry in considered if entry["canonical_id"] not in stored],
    }


async def _record_job(
    session_factory: async_sessionmaker[AsyncSession],
    event_id: str,
    publication_id: int,
    total: int,
) -> int:
    async with session_factory() as session, session.begin():
        await session.execute(
            text(
                """
                INSERT INTO jobs (event_id, kind, status, total, publication_id)
                VALUES (:event_id, 'backfill', 'pending', :total, :publication_id)
                ON CONFLICT (event_id) DO UPDATE SET
                    kind = EXCLUDED.kind,
                    total = EXCLUDED.total,
                    publication_id = EXCLUDED.publication_id
                """
            ),
            {
                "event_id": event_id,
                "total": total,
                "publication_id": publication_id,
            },
        )
    return total


async def _emit_discovered(
    new: list[Candidate], publication_id: int, send_events: SendEvents
) -> int:
    events: list[tuple[str, dict[str, Any]]] = []
    for entry in new:
        try:
            announcement = ArticleDiscovered.model_validate(
                {
                    "canonical_id": entry["canonical_id"],
                    "publication_id": publication_id,
                    "url": entry["url"],
                    "title": entry["title"],
                    "published_at": entry["published_at"],
                    "via": "backfill",
                }
            )
        except ValidationError as exc:
            raise PermanentError(f"unusable feed entry: {exc}") from exc
        events.append((ARTICLE_DISCOVERED, announcement.model_dump(mode="json")))
    size = settings.backfill_batch_size
    for start in range(0, len(events), size):
        await send_events(events[start : start + size])
    return len(events)


async def add_publication(
    runner: StepRunner,
    event: dict[str, object],
    ports: DiscoveryPorts,
    *,
    event_id: str,
) -> dict[str, int]:
    """Register one publication and announce every feed entry not yet stored, durably."""
    added = validate_event(event)
    feed_url = str(added.feed_url)
    choice = await runner.run(
        "match-allowlist", lambda: _match_allowlist(feed_url, ports.publications)
    )
    entries = await runner.run(
        "fetch-feed", lambda: _fetch_entries(choice["feed_url"], ports.fetch_feed)
    )
    publication_id = await runner.run(
        "upsert-publication", lambda: _upsert_publication(ports.session_factory, choice)
    )
    selection = await runner.run(
        "select-new",
        lambda: _select_new(
            entries, choice["slug"], ports.publications, ports.session_factory, publication_id
        ),
    )
    await runner.run(
        "record-job",
        lambda: _record_job(ports.session_factory, event_id, publication_id, len(selection["new"])),
    )
    emitted = await runner.run(
        "emit-discovered",
        lambda: _emit_discovered(selection["new"], publication_id, ports.send_events),
    )
    return {"considered": len(selection["considered"]), "emitted": emitted}
