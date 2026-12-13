"""Backfill (#48): every feed entry, batched announcements and honest job progress."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from living_kb.config import settings
from living_kb.durable import JournalRunner
from living_kb.events import PUBLICATION_ADDED
from living_kb.inngest_app import functions
from living_kb.jobs import read_job_progress
from living_kb.pipelines.discovery import DiscoveryPorts, add_publication
from living_kb.pipelines.ingest import FetchedPage
from living_kb.sources.publications import Publication

SessionFactory = async_sessionmaker[AsyncSession]
FEED_URL = "https://www.example.com/feed"
EXAMPLE = Publication(
    slug="example",
    name="Example Newsletter",
    feed_url=FEED_URL,
    homepage="https://www.example.com",
)


def _rss(count: int) -> str:
    # Twelve entries is more than the old discovery limit of five; dates are newest first.
    body = "".join(
        f"<item><title>Post {n}</title><link>https://www.example.com/p/post-{n}</link>"
        f"<pubDate>{n:02d} Nov 2026 09:00:00 GMT</pubDate></item>"
        for n in range(count, 0, -1)
    )
    return (
        f'<?xml version="1.0"?><rss version="2.0"><channel><title>X</title>{body}</channel></rss>'
    )


class Fetcher:
    def __init__(self, pages: Mapping[str, str]) -> None:
        self.pages = dict(pages)

    async def __call__(self, url: str) -> FetchedPage:
        return FetchedPage(url=url, html=self.pages[url])


class JobReadingSender:
    """Records each batch and the job rows visible at the moment it is sent."""

    def __init__(self, session_factory: SessionFactory) -> None:
        self.session_factory = session_factory
        self.calls: list[list[tuple[str, dict[str, Any]]]] = []
        self.jobs_at_send: list[list[Any]] = []

    async def __call__(self, events: list[tuple[str, dict[str, Any]]]) -> None:
        self.jobs_at_send.append(await _rows(self.session_factory, "SELECT kind, total FROM jobs"))
        self.calls.append(list(events))


async def _rows(session_factory: SessionFactory, sql: str) -> list[Any]:
    async with session_factory() as session:
        return list((await session.execute(text(sql))).all())


async def _store_articles(session_factory: SessionFactory, numbers: list[int]) -> None:
    async with session_factory() as session, session.begin():
        publication_id = await session.scalar(
            text(
                "INSERT INTO publications (slug, name, feed_url, homepage) VALUES "
                "('example', 'Example', :feed, 'https://www.example.com') "
                "ON CONFLICT (slug) DO UPDATE SET name = EXCLUDED.name RETURNING id"
            ),
            {"feed": FEED_URL},
        )
        for n in numbers:
            await session.execute(
                text(
                    "INSERT INTO articles (canonical_id, publication_id, url) "
                    "VALUES (:cid, :pid, :url)"
                ),
                {
                    "cid": f"pub:example:post-{n}",
                    "pid": publication_id,
                    "url": f"https://www.example.com/p/post-{n}",
                },
            )


def _slugs(calls: list[list[tuple[str, dict[str, Any]]]]) -> list[list[str]]:
    return [
        [str(data["canonical_id"]).removeprefix("pub:example:") for _, data in batch]
        for batch in calls
    ]


async def _progress(session_factory: SessionFactory, event_id: str) -> Any:
    async with session_factory() as session:
        return await read_job_progress(session, event_id)


async def _counts(session_factory: SessionFactory) -> list[Any]:
    return await _rows(
        session_factory,
        "SELECT (SELECT count(*) FROM publications), (SELECT count(*) FROM articles), "
        "(SELECT count(*) FROM passages), (SELECT count(*) FROM costs), "
        "(SELECT count(*) FROM jobs)",
    )


class Harness:
    def __init__(self, session_factory: SessionFactory, feed: str) -> None:
        self.sender = JobReadingSender(session_factory)
        self.ports = DiscoveryPorts(
            fetch_feed=Fetcher({FEED_URL: feed}),
            send_events=self.sender,
            session_factory=session_factory,
            publications=[EXAMPLE],
        )
        self.runner = JournalRunner()

    def run(self, event_id: str = "01KBACKFILL") -> dict[str, int]:
        return asyncio.run(
            self.runner.execute(
                lambda runner: add_publication(
                    runner, {"feed_url": FEED_URL}, self.ports, event_id=event_id
                )
            )
        )


@pytest.mark.integration
def test_every_new_entry_is_announced_in_batches_after_the_job_records_the_announced_total(
    session_factory: SessionFactory, clean_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "backfill_batch_size", 4)
    asyncio.run(_store_articles(session_factory, [12, 7, 3]))
    harness = Harness(session_factory, _rss(12))

    result = harness.run()

    assert result == {"considered": 12, "emitted": 9}
    assert _slugs(harness.sender.calls) == [
        ["post-11", "post-10", "post-9", "post-8"],
        ["post-6", "post-5", "post-4", "post-2"],
        ["post-1"],
    ]
    assert all(data["via"] == "backfill" for batch in harness.sender.calls for _, data in batch)
    # The job exists, with the announced (not considered) total, before the first send.
    assert harness.sender.jobs_at_send == [[("backfill", 9)]] * 3


@pytest.mark.integration
def test_a_new_article_count_that_is_a_multiple_of_the_batch_size_sends_no_empty_batch(
    session_factory: SessionFactory, clean_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "backfill_batch_size", 3)
    harness = Harness(session_factory, _rss(6))

    harness.run()

    assert _slugs(harness.sender.calls) == [
        ["post-6", "post-5", "post-4"],
        ["post-3", "post-2", "post-1"],
    ]


@pytest.mark.integration
def test_a_backfill_that_finds_nothing_new_records_a_zero_total_job_that_reads_completed(
    session_factory: SessionFactory, clean_db: None
) -> None:
    asyncio.run(_store_articles(session_factory, [1, 2]))
    harness = Harness(session_factory, _rss(2))

    result = harness.run(event_id="01KNOTHINGNEW")

    assert result == {"considered": 2, "emitted": 0}
    assert harness.sender.calls == []
    assert asyncio.run(_progress(session_factory, "01KNOTHINGNEW")) == {
        "kind": "backfill",
        "status": "completed",
        "total": 0,
        "done": 0,
    }


@pytest.mark.integration
def test_job_progress_ignores_articles_the_publication_had_before_the_job(
    session_factory: SessionFactory, clean_db: None
) -> None:
    # Purpose: progress tells the truth about this job, not the publication's history.
    # Four articles exist already, the feed brings three new ones.
    asyncio.run(_store_articles(session_factory, [1, 2, 3, 4]))
    harness = Harness(session_factory, _rss(7))
    harness.run(event_id="01KHONEST")

    assert asyncio.run(_progress(session_factory, "01KHONEST")) == {
        "kind": "backfill",
        "status": "pending",
        "total": 3,
        "done": 0,
    }

    asyncio.run(_store_articles(session_factory, [5]))
    assert asyncio.run(_progress(session_factory, "01KHONEST"))["done"] == 1

    asyncio.run(_store_articles(session_factory, [6, 7]))
    assert asyncio.run(_progress(session_factory, "01KHONEST")) == {
        "kind": "backfill",
        "status": "completed",
        "total": 3,
        "done": 3,
    }


@pytest.mark.integration
def test_replaying_the_same_backfill_event_announces_nothing_twice_and_writes_nothing(
    session_factory: SessionFactory, clean_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "backfill_batch_size", 2)
    harness = Harness(session_factory, _rss(5))
    first = harness.run()
    sent = len(harness.sender.calls)
    counts = asyncio.run(_counts(session_factory))

    # Two replays, not one: the property must hold every time (checklist §2).
    for _ in range(2):
        assert harness.run() == first
        assert len(harness.sender.calls) == sent
        assert asyncio.run(_counts(session_factory)) == counts

    assert sent == 3
    assert asyncio.run(_rows(session_factory, "SELECT event_id, total FROM jobs")) == [
        ("01KBACKFILL", 5)
    ]


def test_only_one_function_listens_to_publication_added() -> None:
    listeners = [
        fn.local_id
        for fn in functions
        if {"event": PUBLICATION_ADDED}
        in fn.get_config("http://app/api/inngest").main.model_dump(exclude_none=True)["triggers"]
    ]

    assert listeners == ["add-publication"]
