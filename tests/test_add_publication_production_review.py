"""Review follow-ups for the production ports of add-publication (#9)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any, cast

import httpx
import inngest
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from living_kb import inngest_app as app
from living_kb.config import settings
from living_kb.durable import PermanentError
from living_kb.events import ARTICLE_DISCOVERED
from living_kb.inngest_app import handle_add_publication
from living_kb.sources.fetcher import RobotsCache
from living_kb.sources.publications import Publication

SessionFactory = async_sessionmaker[AsyncSession]
FEED_URL = "https://www.example.com/feed"
EXAMPLE = Publication(
    slug="example",
    name="Example Newsletter",
    feed_url=FEED_URL,
    homepage="https://www.example.com",
)


class FakeStep:
    async def run(self, step_id: str, handler: Callable[[], Awaitable[object]]) -> object:
        return await handler()


class FakeEvent:
    def __init__(self, event_id: str, data: dict[str, Any]) -> None:
        self.id = event_id
        self.data = data


class FakeContext:
    def __init__(self, event_id: str, data: dict[str, Any]) -> None:
        self.step = FakeStep()
        self.event = FakeEvent(event_id, data)
        self.run_id = "01KPRODRUN"


def _context(event_id: str) -> inngest.Context:
    return cast(inngest.Context, FakeContext(event_id, {"feed_url": FEED_URL}))


def _rss(*items: tuple[str, str, str]) -> str:
    body = "".join(
        f"<item><title>{title}</title><link>{link}</link><pubDate>{date}</pubDate></item>"
        for title, link, date in items
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel>'
        f"<title>Example</title>{body}</channel></rss>"
    )


def _record_sender(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    sent: list[object] = []

    async def fake_send(events: object) -> list[str]:
        sent.append(events)
        return ["evt_1"]

    monkeypatch.setattr(app.inngest_client, "send", fake_send)
    return sent


async def _rows(session_factory: SessionFactory, sql: str) -> list[Any]:
    async with session_factory() as session:
        return list((await session.execute(text(sql))).all())


@pytest.fixture(autouse=True)
def production_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(app, "publications", [EXAMPLE])
    monkeypatch.setattr(app, "_robots_cache", RobotsCache())


@pytest.mark.integration
def test_the_production_branch_uses_the_polite_fetcher_and_real_batch_sender(
    session_factory: SessionFactory, clean_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = _record_sender(monkeypatch)
    seen: list[str] = []
    feed = _rss(("One", "https://www.example.com/p/one", "Mon, 02 Nov 2026 09:00:00 GMT"))

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        assert request.headers["user-agent"] == settings.user_agent
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /\n")
        return httpx.Response(200, text=feed)

    result = asyncio.run(
        handle_add_publication(_context("01KPRODONE"), transport=httpx.MockTransport(handler))
    )

    assert result == {"considered": 1, "emitted": 1}
    assert seen == ["https://www.example.com/robots.txt", FEED_URL]
    (called,) = sent
    assert isinstance(called, list)
    assert [event.name for event in called if isinstance(event, inngest.Event)] == [
        ARTICLE_DISCOVERED
    ]
    assert asyncio.run(_rows(session_factory, "SELECT event_id, status, total FROM jobs")) == [
        ("01KPRODONE", "pending", 1)
    ]
    assert asyncio.run(
        _rows(
            session_factory,
            "SELECT name, feed_url FROM publications WHERE slug = 'example'",
        )
    ) == [("Example Newsletter", FEED_URL)]


@pytest.mark.integration
def test_the_production_branch_refuses_an_off_allowlist_redirect(
    session_factory: SessionFactory, clean_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = _record_sender(monkeypatch)
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /\n")
        return httpx.Response(302, headers={"Location": "https://evil.example.org/feed"})

    with pytest.raises(inngest.NonRetriableError, match="evil.example.org") as raised:
        asyncio.run(
            handle_add_publication(_context("01KPRODREDIR"), transport=httpx.MockTransport(handler))
        )

    assert isinstance(raised.value.__cause__, PermanentError)
    assert seen == ["https://www.example.com/robots.txt", FEED_URL]
    assert sent == []


@pytest.mark.integration
def test_the_production_branch_honours_robots_txt(
    session_factory: SessionFactory, clean_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = _record_sender(monkeypatch)
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, text="User-agent: *\nDisallow: /feed\n")

    with pytest.raises(inngest.NonRetriableError, match="robots.txt disallows"):
        asyncio.run(
            handle_add_publication(
                _context("01KPRODROBOTS"), transport=httpx.MockTransport(handler)
            )
        )

    assert seen == ["https://www.example.com/robots.txt"]
    assert sent == []


@pytest.mark.integration
def test_the_production_branch_does_not_send_an_empty_batch(
    session_factory: SessionFactory, clean_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = _record_sender(monkeypatch)
    feed = '<?xml version="1.0"?><rss version="2.0"><channel><title>X</title></channel></rss>'

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /\n")
        return httpx.Response(200, text=feed)

    result = asyncio.run(
        handle_add_publication(_context("01KPRODEMPTY"), transport=httpx.MockTransport(handler))
    )

    assert result == {"considered": 0, "emitted": 0}
    assert sent == []
