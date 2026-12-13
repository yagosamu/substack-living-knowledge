"""Review follow-ups for discovery (#9): gaps the contract fixtures do not cover."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from living_kb.config import settings
from living_kb.durable import JournalRunner, PermanentError
from living_kb.pipelines.discovery import DiscoveryPorts, add_publication
from living_kb.pipelines.ingest import FetchedPage
from living_kb.sources.publications import Publication

SessionFactory = async_sessionmaker[AsyncSession]
FEED_URL = "https://www.example.com/feed"
OTHER_FEED_URL = "https://other.example.net/feed"
EXAMPLE = Publication(
    slug="example",
    name="Example Newsletter",
    feed_url=FEED_URL,
    homepage="https://www.example.com",
)
OTHER = Publication(
    slug="other",
    name="Other Newsletter",
    feed_url=OTHER_FEED_URL,
    homepage="https://other.example.net",
)


class Fetcher:
    def __init__(self, pages: Mapping[str, str]) -> None:
        self.pages = dict(pages)
        self.calls: list[str] = []

    async def __call__(self, url: str) -> FetchedPage:
        self.calls.append(url)
        if url not in self.pages:
            raise AssertionError(f"unexpected feed URL: {url}")
        return FetchedPage(url=url, html=self.pages[url])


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
    return (
        '<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel>'
        f"<title>Example</title>{body}</channel></rss>"
    )


def _run(
    session_factory: SessionFactory,
    feed: str,
    *,
    event_url: str = FEED_URL,
    publications: tuple[Publication, ...] = (EXAMPLE,),
    event_id: str = "01KREVIEW",
    feed_urls: tuple[str, ...] = (FEED_URL,),
) -> tuple[dict[str, int], Sender, Fetcher]:
    fetcher = Fetcher({url: feed for url in feed_urls})
    sender = Sender()
    ports = DiscoveryPorts(fetcher, sender, session_factory, publications)
    result = asyncio.run(
        JournalRunner().execute(
            lambda runner: add_publication(
                runner, {"feed_url": event_url}, ports, event_id=event_id
            )
        )
    )
    return result, sender, fetcher


async def _rows(session_factory: SessionFactory, sql: str) -> list[Any]:
    async with session_factory() as session:
        return list((await session.execute(text(sql))).all())


@pytest.mark.parametrize(
    ("feed", "message"),
    [
        ("<html><body>not a feed</body></html>", "not an RSS feed"),
        ('<?xml version="1.0"?><rss><channel><title>X</title><item>', "malformed XML"),
    ],
    ids=["non-feed", "malformed"],
)
@pytest.mark.integration
def test_non_feeds_fail_permanently_without_recording_a_job(
    session_factory: SessionFactory, clean_db: None, feed: str, message: str
) -> None:
    with pytest.raises(PermanentError, match=message):
        _run(session_factory, feed)

    assert asyncio.run(_rows(session_factory, "SELECT count(*) FROM jobs")) == [(0,)]


@pytest.mark.integration
def test_an_empty_feed_is_valid_and_emits_nothing(
    session_factory: SessionFactory, clean_db: None
) -> None:
    feed = '<?xml version="1.0"?><rss version="2.0"><channel><title>X</title></channel></rss>'

    result, sender, _ = _run(session_factory, feed)

    assert result == {"considered": 0, "emitted": 0}
    assert sender.calls == []


@pytest.mark.integration
def test_the_registry_feed_url_is_fetched_and_stored_not_the_events_path(
    session_factory: SessionFactory, clean_db: None
) -> None:
    feed = _rss(("One", "https://www.example.com/p/one", "Mon, 02 Nov 2026 09:00:00 GMT"))

    result, sender, fetcher = _run(
        session_factory,
        feed,
        event_url="https://www.example.com/about",
        event_id="01KREGFEED",
    )

    assert result == {"considered": 1, "emitted": 1}
    assert fetcher.calls == [FEED_URL]
    (publication_id, name, stored_feed_url, homepage, active) = asyncio.run(
        _rows(
            session_factory,
            "SELECT id, name, feed_url, homepage, active FROM publications WHERE slug = 'example'",
        )
    )[0]
    assert (name, stored_feed_url, homepage, active) == (
        "Example Newsletter",
        FEED_URL,
        "https://www.example.com",
        True,
    )
    assert sender.calls[0][0][1]["publication_id"] == publication_id


@pytest.mark.integration
def test_re_registration_refreshes_registry_fields_and_reactivates_the_publication(
    session_factory: SessionFactory, clean_db: None
) -> None:
    async def seed() -> None:
        async with session_factory() as session, session.begin():
            await session.execute(
                text(
                    "INSERT INTO publications (slug, name, feed_url, homepage, active) "
                    "VALUES ('example', 'Old Name', 'https://www.example.com/old-feed', "
                    "'https://www.example.com/old-home', FALSE)"
                )
            )

    asyncio.run(seed())
    feed = _rss(("One", "https://www.example.com/p/one", "Mon, 02 Nov 2026 09:00:00 GMT"))

    _, _, fetcher = _run(
        session_factory,
        feed,
        event_url="https://www.example.com/old-feed",
        event_id="01KREGFRESH",
    )

    assert fetcher.calls == [FEED_URL]
    (name, stored_feed_url, homepage, active) = asyncio.run(
        _rows(
            session_factory,
            "SELECT name, feed_url, homepage, active FROM publications WHERE slug = 'example'",
        )
    )[0]
    assert (name, stored_feed_url, homepage, active) == (
        "Example Newsletter",
        FEED_URL,
        "https://www.example.com",
        True,
    )


@pytest.mark.integration
def test_announcements_are_sent_in_batches_of_the_configured_size_with_the_partial_last(
    session_factory: SessionFactory, clean_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "backfill_batch_size", 2)
    feed = _rss(
        ("E", "https://www.example.com/p/e", "Fri, 13 Nov 2026 09:00:00 GMT"),
        ("D", "https://www.example.com/p/d", "Thu, 12 Nov 2026 09:00:00 GMT"),
        ("C", "https://www.example.com/p/c", "Wed, 11 Nov 2026 09:00:00 GMT"),
        ("B", "https://www.example.com/p/b", "Tue, 10 Nov 2026 09:00:00 GMT"),
        ("A", "https://www.example.com/p/a", "Mon, 09 Nov 2026 09:00:00 GMT"),
    )

    result, sender, _ = _run(session_factory, feed, event_id="01KLIMIT")

    assert result == {"considered": 5, "emitted": 5}
    assert [
        [str(data["canonical_id"]).removeprefix("pub:example:") for _, data in batch]
        for batch in sender.calls
    ] == [["e", "d"], ["c", "b"], ["a"]]


@pytest.mark.integration
def test_an_entry_pointing_at_another_allowlisted_publication_is_dropped(
    session_factory: SessionFactory, clean_db: None
) -> None:
    feed = _rss(
        ("Elsewhere", "https://other.example.net/p/elsewhere", "Sun, 15 Nov 2026 09:00:00 GMT"),
        ("Mine", "https://www.example.com/p/mine", "Sat, 14 Nov 2026 09:00:00 GMT"),
    )

    result, sender, _ = _run(
        session_factory, feed, publications=(EXAMPLE, OTHER), event_id="01KSLUG"
    )

    assert result == {"considered": 1, "emitted": 1}
    assert [str(data["canonical_id"]) for _, data in sender.calls[0]] == ["pub:example:mine"]


@pytest.mark.integration
def test_an_entry_without_a_title_is_dropped(
    session_factory: SessionFactory, clean_db: None
) -> None:
    feed = _rss(
        ("", "https://www.example.com/p/no-title", "Sun, 15 Nov 2026 09:00:00 GMT"),
        ("Mine", "https://www.example.com/p/mine", "Sat, 14 Nov 2026 09:00:00 GMT"),
    )

    result, sender, _ = _run(session_factory, feed, event_id="01KTITLE")

    assert result == {"considered": 1, "emitted": 1}
    assert [str(data["canonical_id"]) for _, data in sender.calls[0]] == ["pub:example:mine"]


@pytest.mark.integration
def test_a_non_ascii_title_survives_the_feed_encoding(
    session_factory: SessionFactory, clean_db: None
) -> None:
    feed = _rss(
        ("Café — agents", "https://www.example.com/p/cafe", "Mon, 02 Nov 2026 09:00:00 GMT")
    )

    _, sender, _ = _run(session_factory, feed, event_id="01KUTF8")

    assert sender.calls[0][0][1]["title"] == "Café — agents"


@pytest.mark.integration
def test_the_job_is_recorded_as_a_pending_backfill_with_the_announced_total(
    session_factory: SessionFactory, clean_db: None
) -> None:
    feed = _rss(
        ("E", "https://www.example.com/p/e", "Fri, 13 Nov 2026 09:00:00 GMT"),
        ("D", "https://www.example.com/p/d", "Thu, 12 Nov 2026 09:00:00 GMT"),
    )

    _run(session_factory, feed, event_id="01KJOBSTATUS")

    assert asyncio.run(_rows(session_factory, "SELECT status, total, kind FROM jobs")) == [
        ("pending", 2, "backfill")
    ]


@pytest.mark.integration
def test_a_clean_duplicate_wins_even_when_the_tracked_one_is_processed_last(
    session_factory: SessionFactory, clean_db: None
) -> None:
    feed = _rss(
        ("Clean", "https://www.example.com/p/post-g", "Sun, 15 Nov 2026 09:00:00 GMT"),
        ("E", "https://www.example.com/p/e", "Sat, 14 Nov 2026 09:00:00 GMT"),
        ("D", "https://www.example.com/p/d", "Fri, 13 Nov 2026 09:00:00 GMT"),
        ("C", "https://www.example.com/p/c", "Thu, 12 Nov 2026 09:00:00 GMT"),
        ("B", "https://www.example.com/p/b", "Wed, 11 Nov 2026 09:00:00 GMT"),
        ("A", "https://www.example.com/p/a", "Tue, 10 Nov 2026 09:00:00 GMT"),
        ("Tracked", "https://www.example.com/p/post-g?utm=x", "Mon, 31 Oct 2026 09:00:00 GMT"),
    )

    result, sender, _ = _run(session_factory, feed, event_id="01KDEDUPE")

    assert result == {"considered": 6, "emitted": 6}
    assert [
        str(data["canonical_id"]).removeprefix("pub:example:") for _, data in sender.calls[0]
    ] == ["post-g", "e", "d", "c", "b", "a"]
    assert all("utm" not in str(data["url"]) for _, data in sender.calls[0])
