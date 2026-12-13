"""Contract tests for add-publication (#9): the discovery pipeline seam, against the real
test database, with the JournalRunner fake and fake ports (feed HTTP, batched event sender).
Read docs/contract-checklist.md before changing these."""

import asyncio
import dataclasses
from collections.abc import Callable, Coroutine, Mapping
from pathlib import Path
from typing import Any, cast

import inngest
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from living_kb.durable import InjectedFailure, JournalRunner, PermanentError, StepRunner
from living_kb.inngest_app import handle_add_publication
from living_kb.pipelines.discovery import DiscoveryPorts, add_publication
from living_kb.pipelines.ingest import FetchedPage
from living_kb.sources.publications import Publication

SessionFactory = async_sessionmaker[AsyncSession]

FEED_URL = "https://www.example.com/feed"
FEED = (Path(__file__).parent / "fixtures" / "feeds" / "example-seven.xml").read_text()
EVENT_ID = "01KDISCOVERYEVENT0000000001"
# The registry is the source of truth: its name deliberately differs from the event's.
EXAMPLE = Publication(
    slug="example",
    name="Example Newsletter",
    feed_url=FEED_URL,
    homepage="https://www.example.com",
)
ALL_SEVEN = [
    "post-seven",
    "post-six",
    "post-five",
    "post-four",
    "post-three",
    "post-two",
    "post-one",
]


class FakeFetcher:
    def __init__(self, pages: Mapping[str, str]) -> None:
        self.pages = dict(pages)
        self.calls: list[str] = []

    async def __call__(self, url: str) -> FetchedPage:
        self.calls.append(url)
        return FetchedPage(url=url, html=self.pages[url])


class RecordingBatchSender:
    """Records each send call; a call carries the whole batch."""

    def __init__(self) -> None:
        self.calls: list[list[tuple[str, dict[str, Any]]]] = []

    async def __call__(self, events: list[tuple[str, dict[str, Any]]]) -> None:
        self.calls.append(list(events))


class Harness:
    def __init__(self, session_factory: SessionFactory) -> None:
        self.fetcher = FakeFetcher({FEED_URL: FEED})
        self.sender = RecordingBatchSender()
        self.ports = DiscoveryPorts(
            fetch_feed=self.fetcher,
            send_events=self.sender,
            session_factory=session_factory,
            publications=[EXAMPLE],
        )

    def event(self, **overrides: object) -> dict[str, object]:
        event: dict[str, object] = {"feed_url": FEED_URL, "name": "Name typed by the operator"}
        event.update(overrides)
        return event

    def pipeline(
        self, event: dict[str, object], event_id: str = EVENT_ID
    ) -> Callable[[StepRunner], Coroutine[Any, Any, Any]]:
        return lambda runner: add_publication(runner, event, self.ports, event_id=event_id)


async def _rows(session_factory: SessionFactory, sql: str) -> list[Any]:
    async with session_factory() as session:
        return list((await session.execute(text(sql))).all())


def _slugs(batch: list[tuple[str, dict[str, Any]]]) -> list[str]:
    return [str(data["canonical_id"]).removeprefix("pub:example:") for _, data in batch]


@pytest.fixture
def harness(session_factory: SessionFactory, clean_db: None) -> Harness:
    return Harness(session_factory)


@pytest.mark.integration
def test_first_registration_stores_the_publication_and_announces_every_entry_in_one_batch(
    harness: Harness, session_factory: SessionFactory
) -> None:
    result = asyncio.run(JournalRunner().execute(harness.pipeline(harness.event())))

    (publication,) = asyncio.run(
        _rows(session_factory, "SELECT id, slug, name, feed_url, homepage FROM publications")
    )
    assert (publication.slug, publication.name) == ("example", "Example Newsletter")
    assert (publication.feed_url, publication.homepage) == (FEED_URL, "https://www.example.com")

    (batch,) = harness.sender.calls
    assert _slugs(batch) == ALL_SEVEN
    name, first = batch[0]
    assert name == "kb/article.discovered"
    assert first == {
        "canonical_id": "pub:example:post-seven",
        "publication_id": publication.id,
        "url": "https://www.example.com/p/post-seven",
        "title": "Post Seven",
        "published_at": "2026-11-07T09:00:00Z",
        "via": "backfill",
    }

    (job,) = asyncio.run(
        _rows(session_factory, "SELECT event_id, kind, total, publication_id FROM jobs")
    )
    assert (job.event_id, job.kind, job.total, job.publication_id) == (
        EVENT_ID,
        "backfill",
        7,
        publication.id,
    )
    assert result == {"considered": 7, "emitted": 7}


async def _store_articles(session_factory: SessionFactory, slugs: list[str]) -> None:
    async with session_factory() as session:
        publication_id = await session.scalar(
            text("SELECT id FROM publications WHERE slug = 'example'")
        )
        for slug in slugs:
            await session.execute(
                text(
                    "INSERT INTO articles (canonical_id, publication_id, url) "
                    "VALUES (:cid, :pid, :url)"
                ),
                {
                    "cid": f"pub:example:{slug}",
                    "pid": publication_id,
                    "url": f"https://www.example.com/p/{slug}",
                },
            )
        await session.commit()


@pytest.mark.integration
def test_re_registering_announces_only_the_articles_not_yet_stored(
    harness: Harness, session_factory: SessionFactory
) -> None:
    asyncio.run(JournalRunner().execute(harness.pipeline(harness.event())))
    asyncio.run(_store_articles(session_factory, ["post-six", "post-four"]))

    result = asyncio.run(
        JournalRunner().execute(harness.pipeline(harness.event(), event_id="01KSECONDEVENT"))
    )

    assert _slugs(harness.sender.calls[-1]) == [
        "post-seven",
        "post-five",
        "post-three",
        "post-two",
        "post-one",
    ]
    assert result == {"considered": 7, "emitted": 5}


@pytest.mark.integration
def test_re_registering_with_everything_stored_sends_nothing_at_all(
    harness: Harness, session_factory: SessionFactory
) -> None:
    # An empty batch is still a network call to the event API: skip it entirely.
    asyncio.run(JournalRunner().execute(harness.pipeline(harness.event())))
    asyncio.run(_store_articles(session_factory, ALL_SEVEN))
    sends_before = len(harness.sender.calls)

    result = asyncio.run(
        JournalRunner().execute(harness.pipeline(harness.event(), event_id="01KTHIRDEVENT"))
    )

    assert len(harness.sender.calls) == sends_before
    assert result == {"considered": 7, "emitted": 0}


@pytest.mark.integration
def test_a_feed_outside_the_allowlist_fails_permanently_without_being_fetched(
    harness: Harness, session_factory: SessionFactory
) -> None:
    event = harness.event(feed_url="https://evil.example.io/feed")

    with pytest.raises(PermanentError, match="evil.example.io"):
        asyncio.run(JournalRunner().execute(harness.pipeline(event)))

    assert harness.fetcher.calls == []
    assert harness.sender.calls == []
    assert asyncio.run(_rows(session_factory, "SELECT count(*) FROM publications")) == [(0,)]


def _rss(*items: tuple[str, str, str]) -> str:
    body = "".join(
        f"<item><title>{title}</title><link>{link}</link><pubDate>{date}</pubDate></item>"
        for title, link, date in items
    )
    return (
        f'<?xml version="1.0"?><rss version="2.0"><channel><title>X</title>{body}</channel></rss>'
    )


@pytest.mark.integration
def test_a_two_entry_feed_considers_both(harness: Harness, session_factory: SessionFactory) -> None:
    harness.fetcher.pages[FEED_URL] = _rss(
        ("Only One", "https://www.example.com/p/only-one", "Mon, 02 Nov 2026 09:00:00 GMT"),
        ("Only Two", "https://www.example.com/p/only-two", "Tue, 03 Nov 2026 09:00:00 GMT"),
    )

    result = asyncio.run(JournalRunner().execute(harness.pipeline(harness.event())))

    assert _slugs(harness.sender.calls[0]) == ["only-two", "only-one"]
    assert result == {"considered": 2, "emitted": 2}
    assert asyncio.run(_rows(session_factory, "SELECT total FROM jobs")) == [(2,)]


@pytest.mark.integration
def test_unusable_feed_entries_are_dropped_and_every_usable_one_is_announced(
    harness: Harness,
) -> None:
    # Newest first: an off-allowlist link, a link with no post slug, and a tracking-param
    # duplicate of a real post. None of them is announced.
    harness.fetcher.pages[FEED_URL] = _rss(
        ("Elsewhere", "https://other.example.io/p/elsewhere", "Sun, 15 Nov 2026 09:00:00 GMT"),
        ("Homepage", "https://www.example.com/", "Sat, 14 Nov 2026 09:00:00 GMT"),
        ("Dup", "https://www.example.com/p/post-g?utm_source=x", "Fri, 13 Nov 2026 09:00:00 GMT"),
        ("G", "https://www.example.com/p/post-g", "Thu, 12 Nov 2026 09:00:00 GMT"),
        ("F", "https://www.example.com/p/post-f", "Wed, 11 Nov 2026 09:00:00 GMT"),
        ("E", "https://www.example.com/p/post-e", "Tue, 10 Nov 2026 09:00:00 GMT"),
        ("D", "https://www.example.com/p/post-d", "Mon, 09 Nov 2026 09:00:00 GMT"),
        ("C", "https://www.example.com/p/post-c", "Sun, 08 Nov 2026 09:00:00 GMT"),
        ("B", "https://www.example.com/p/post-b", "Sat, 07 Nov 2026 09:00:00 GMT"),
    )

    result = asyncio.run(JournalRunner().execute(harness.pipeline(harness.event())))

    assert _slugs(harness.sender.calls[0]) == [
        "post-g",
        "post-f",
        "post-e",
        "post-d",
        "post-c",
        "post-b",
    ]
    assert result == {"considered": 6, "emitted": 6}


@pytest.mark.integration
def test_a_failed_send_is_retried_without_refetching_the_feed_or_duplicating_the_job(
    harness: Harness, session_factory: SessionFactory
) -> None:
    runner = JournalRunner()
    runner.fail_next("emit-discovered")

    with pytest.raises(InjectedFailure):
        asyncio.run(runner.execute(harness.pipeline(harness.event())))
    asyncio.run(runner.execute(harness.pipeline(harness.event())))

    assert harness.fetcher.calls == [FEED_URL]
    assert len(harness.sender.calls) == 1
    assert asyncio.run(_rows(session_factory, "SELECT count(*) FROM jobs")) == [(1,)]


@pytest.mark.integration
def test_record_job_dying_after_its_commit_is_safe_to_retry(
    harness: Harness, session_factory: SessionFactory
) -> None:
    # At-least-once (ADR 0003 rule 1): the job row was committed, then the process died
    # before the journal recorded the step, so the retry inserts the same job again.
    runner = JournalRunner()
    runner.fail_next("record-job", after_side_effect=True)

    with pytest.raises(InjectedFailure):
        asyncio.run(runner.execute(harness.pipeline(harness.event())))
    asyncio.run(runner.execute(harness.pipeline(harness.event())))

    assert asyncio.run(_rows(session_factory, "SELECT event_id, total FROM jobs")) == [
        (EVENT_ID, 7)
    ]
    assert len(harness.sender.calls) == 1


class RecordingRunner:
    """Wraps a JournalRunner and records the step names asked for, in order."""

    def __init__(self, inner: JournalRunner) -> None:
        self.inner = inner
        self.names: list[str] = []

    async def run(self, name: str, fn: Callable[[], Any]) -> Any:
        self.names.append(name)
        return await self.inner.run(name, fn)


@pytest.mark.integration
@pytest.mark.parametrize(
    "event",
    [{}, {"feed_url": None}, {"feed_url": "not a url"}, {"feed_url": "ftp://www.example.com/feed"}],
    ids=["missing", "null", "not-a-url", "not-http"],
)
def test_a_malformed_event_fails_permanently_before_any_step(
    harness: Harness, event: dict[str, object]
) -> None:
    runner = RecordingRunner(JournalRunner())

    with pytest.raises(PermanentError):
        asyncio.run(add_publication(runner, event, harness.ports, event_id=EVENT_ID))

    assert runner.names == []


@pytest.mark.integration
def test_discovery_runs_six_named_steps_in_order(harness: Harness) -> None:
    runner = RecordingRunner(JournalRunner())

    asyncio.run(add_publication(runner, harness.event(), harness.ports, event_id=EVENT_ID))

    assert runner.names == [
        "match-allowlist",
        "fetch-feed",
        "upsert-publication",
        "select-new",
        "record-job",
        "emit-discovered",
    ]


class _Step:
    async def run(self, step_id: str, handler: Callable[[], Any]) -> object:
        return await handler()


class _Event:
    def __init__(self, event_id: str, data: dict[str, Any]) -> None:
        self.id = event_id
        self.data = data


class _Context:
    def __init__(self, event_id: str, data: dict[str, Any]) -> None:
        self.step = _Step()
        self.event = _Event(event_id, data)
        self.run_id = "01KRUNFORHANDLER"


@pytest.mark.integration
def test_the_production_handler_keys_the_job_by_the_triggering_event_id(
    harness: Harness, session_factory: SessionFactory
) -> None:
    # The engine's event id, not the run id or anything invented, keys the job (#12 polls it).
    ctx = cast(inngest.Context, _Context("01KTRIGGERINGEVENT", harness.event()))

    asyncio.run(handle_add_publication(ctx, ports=harness.ports))

    assert asyncio.run(_rows(session_factory, "SELECT event_id FROM jobs")) == [
        ("01KTRIGGERINGEVENT",)
    ]


class CountingSessionFactory:
    """Counts how often the pipeline opens the database."""

    def __init__(self, inner: SessionFactory) -> None:
        self.inner = inner
        self.opened = 0

    def __call__(self) -> AsyncSession:
        self.opened += 1
        return self.inner()


@pytest.mark.integration
def test_a_retry_after_a_failed_send_reads_and_writes_nothing_already_journaled(
    harness: Harness, session_factory: SessionFactory
) -> None:
    # The publication upsert, the stored-articles read and the job write all live in
    # steps (ADR 0003 rule 2), so a retry of the send step replays them from the journal.
    counting = CountingSessionFactory(session_factory)
    ports = dataclasses.replace(harness.ports, session_factory=counting)  # type: ignore[arg-type]
    runner = JournalRunner()
    runner.fail_next("emit-discovered")

    def pipeline(r: StepRunner) -> Coroutine[Any, Any, Any]:
        return add_publication(r, harness.event(), ports, event_id=EVENT_ID)

    with pytest.raises(InjectedFailure):
        asyncio.run(runner.execute(pipeline))
    opened_before_retry = counting.opened

    asyncio.run(runner.execute(pipeline))

    assert counting.opened == opened_before_retry
    assert len(harness.sender.calls) == 1


@pytest.mark.integration
def test_a_heavy_feed_never_puts_its_raw_xml_in_the_journal(harness: Harness) -> None:
    # ADR 0003 rule 4: only the parsed entries are journaled, never the feed document.
    padded = FEED.replace(
        "<title>Example Newsletter</title>",
        "<title>Example Newsletter</title><description>" + "padding " * 40_000 + "</description>",
    )
    assert len(padded) > 300_000
    harness.fetcher.pages[FEED_URL] = padded

    result = asyncio.run(
        JournalRunner(max_output_bytes=50_000).execute(harness.pipeline(harness.event()))
    )

    assert result == {"considered": 7, "emitted": 7}
