"""Extra discovery tests (#9): cases the contract fixtures do not discriminate."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from living_kb.durable import JournalRunner
from living_kb.pipelines.discovery import DiscoveryPorts, add_publication
from living_kb.pipelines.ingest import FetchedPage
from living_kb.sources.publications import Publication

SessionFactory = async_sessionmaker[AsyncSession]
FEED_URL = "https://www.example.com/feed"
FEED = (Path(__file__).parent / "fixtures" / "feeds" / "example-seven.xml").read_text()
EXAMPLE = Publication(
    slug="example",
    name="Example Newsletter",
    feed_url=FEED_URL,
    homepage="https://www.example.com",
)


class Fetcher:
    def __init__(self, feed: str) -> None:
        self.feed = feed

    async def __call__(self, url: str) -> FetchedPage:
        return FetchedPage(url=url, html=self.feed)


class Sender:
    def __init__(self) -> None:
        self.calls: list[list[tuple[str, dict[str, Any]]]] = []

    async def __call__(self, events: list[tuple[str, dict[str, Any]]]) -> None:
        self.calls.append(events)


def _rss(*items: tuple[str, str, str]) -> str:
    body = "".join(
        f"<item><title>{title}</title><link>{link}</link><pubDate>{date}</pubDate></item>"
        for title, link, date in items
    )
    header = '<?xml version="1.0"?><rss version="2.0"><channel><title>X</title>'
    return header + body + "</channel></rss>"


@pytest.mark.integration
def test_the_event_uses_the_upserted_publication_id_not_an_assumed_one(
    session_factory: SessionFactory, clean_db: None
) -> None:
    async def seed() -> None:
        async with session_factory() as session, session.begin():
            await session.execute(
                text(
                    "INSERT INTO publications (slug, name, feed_url, homepage) "
                    "VALUES ('other', 'Other', 'https://other.test/feed', 'https://other.test')"
                )
            )

    asyncio.run(seed())
    sender = Sender()
    ports = DiscoveryPorts(Fetcher(FEED), sender, session_factory, [EXAMPLE])
    asyncio.run(
        JournalRunner().execute(
            lambda runner: add_publication(
                runner, {"feed_url": FEED_URL}, ports, event_id="01KEXTRAONE"
            )
        )
    )

    async def publication_id() -> int:
        async with session_factory() as session:
            return int(
                await session.scalar(text("SELECT id FROM publications WHERE slug = 'example'"))
            )

    expected = asyncio.run(publication_id())
    assert expected != 1
    assert sender.calls[0][0][1]["publication_id"] == expected


@pytest.mark.integration
def test_a_replaced_duplicate_keeps_its_own_date_when_taking_the_newest(
    session_factory: SessionFactory, clean_db: None
) -> None:
    feed = _rss(
        ("Tracked", "https://www.example.com/p/post-g?utm=x", "Sun, 15 Nov 2026 09:00:00 GMT"),
        ("F", "https://www.example.com/p/post-f", "Thu, 04 Nov 2026 09:00:00 GMT"),
        ("E", "https://www.example.com/p/post-e", "Wed, 03 Nov 2026 09:00:00 GMT"),
        ("D", "https://www.example.com/p/post-d", "Tue, 02 Nov 2026 09:00:00 GMT"),
        ("C", "https://www.example.com/p/post-c", "Mon, 01 Nov 2026 09:00:00 GMT"),
        ("B", "https://www.example.com/p/post-b", "Sun, 31 Oct 2026 09:00:00 GMT"),
        ("Clean", "https://www.example.com/p/post-g", "Sat, 30 Oct 2026 09:00:00 GMT"),
    )
    sender = Sender()
    ports = DiscoveryPorts(Fetcher(feed), sender, session_factory, [EXAMPLE])

    result = asyncio.run(
        JournalRunner().execute(
            lambda runner: add_publication(
                runner, {"feed_url": FEED_URL}, ports, event_id="01KEXTRATWO"
            )
        )
    )

    assert [
        str(data["canonical_id"]).removeprefix("pub:example:") for _, data in sender.calls[0]
    ] == ["post-f", "post-e", "post-d", "post-c", "post-b", "post-g"]
    assert result == {"considered": 6, "emitted": 6}
