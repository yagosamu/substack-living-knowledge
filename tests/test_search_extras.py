"""Behavioural extras for #10: ranking functions, boundaries, tie-breaks and cost timing."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from living_kb.api import app, get_query_embedder
from living_kb.retrieval import DENSE_SQL, SearchResult
from living_kb.sources.embedder import EmbeddedTexts

SessionFactory = async_sessionmaker[AsyncSession]
VECTOR = "[1," + ",".join("0" for _ in range(1535)) + "]"


class FakeEmbedder:
    def __init__(self, vector: list[float] | None = None) -> None:
        self.calls: list[list[str]] = []
        self.vector = vector

    async def __call__(self, texts: list[str]) -> EmbeddedTexts:
        self.calls.append(list(texts))
        vector = self.vector if self.vector is not None else [1.0] + [0.0] * 1535
        return {
            "vectors": [list(vector) for _ in texts],
            "usage": {
                "model": "text-embedding-3-small",
                "input_tokens": 12,
                "estimated_usd": 0.000001,
            },
        }


async def seed(session_factory: SessionFactory, passages: list[tuple[int, str, str]]) -> None:
    async with session_factory() as session:
        pub = await session.scalar(
            text(
                "INSERT INTO publications (slug, name, feed_url, homepage) VALUES "
                "('extras', 'Extras', 'https://extras.test/feed', 'https://extras.test') "
                "RETURNING id"
            )
        )
        for passage_id, label, body in passages:
            article = await session.scalar(
                text(
                    "INSERT INTO articles (canonical_id, publication_id, url, title, status) "
                    "VALUES (:cid, :pub, :url, :title, 'ingested') RETURNING id"
                ),
                {
                    "cid": f"pub:extras:{label}",
                    "pub": pub,
                    "url": f"https://extras.test/{label}",
                    "title": label,
                },
            )
            await session.execute(
                text(
                    "INSERT INTO passages (id, article_id, chunk_index, text, embedding) "
                    "VALUES (:id, :article, 0, :body, CAST(:vector AS vector))"
                ),
                {"id": passage_id, "article": article, "body": body, "vector": VECTOR},
            )
        await session.commit()


async def count_costs(session_factory: SessionFactory) -> int:
    async with session_factory() as session:
        return int((await session.scalar(text("SELECT count(*) FROM costs"))) or 0)


def titles(response: Any) -> list[str]:
    return [result["title"] for result in response.json()["results"]]


@pytest.fixture
def embedder(session_factory: SessionFactory, clean_db: None) -> Iterator[FakeEmbedder]:
    fake = FakeEmbedder()
    app.dependency_overrides[get_query_embedder] = lambda: fake
    yield fake
    app.dependency_overrides.pop(get_query_embedder, None)


@pytest.mark.integration
def test_websearch_phrases_are_not_plain_and_queries(
    embedder: FakeEmbedder, session_factory: SessionFactory
) -> None:
    asyncio.run(
        seed(
            session_factory,
            [
                (1, "Phrase", "durable checkpoints keep runs safe"),
                (2, "Reversed", "checkpoints durable keep runs safe"),
            ],
        )
    )
    with TestClient(app) as client:
        response = client.get("/search", params={"q": '"durable checkpoints"', "mode": "sparse"})

    assert response.status_code == 200
    assert titles(response) == ["Phrase"]


@pytest.mark.integration
def test_full_text_ranking_rewards_cover_density(
    embedder: FakeEmbedder, session_factory: SessionFactory
) -> None:
    filler = "alpha beta gamma delta epsilon zeta eta theta iota kappa lambda mu nu xi omicron"
    spread = f"durable {filler} checkpoints durable {filler} checkpoints"
    repeated = (
        "durable durable durable durable durable "
        "checkpoints checkpoints checkpoints checkpoints checkpoints"
    )
    asyncio.run(
        seed(
            session_factory,
            [(1, "Spread", spread), (2, "Repeated", repeated)],
        )
    )
    with TestClient(app) as client:
        response = client.get("/search", params={"q": "durable checkpoints", "mode": "sparse"})

    assert response.status_code == 200
    assert titles(response) == ["Spread", "Repeated"]


@pytest.mark.integration
def test_dense_search_uses_the_cosine_hnsw_index(
    embedder: FakeEmbedder, session_factory: SessionFactory
) -> None:
    asyncio.run(seed(session_factory, [(1, "Indexed", "durable checkpoints")]))

    async def plan() -> list[str]:
        async with session_factory() as session:
            await session.execute(text("SET LOCAL enable_seqscan = off"))
            rows = (
                await session.execute(
                    text(f"EXPLAIN {DENSE_SQL}"),
                    {"vector": VECTOR, "candidate_limit": 100},
                )
            ).all()
            return [str(row[0]) for row in rows]

    assert any("ix_passages_embedding_hnsw" in line for line in asyncio.run(plan()))


@pytest.mark.integration
def test_equal_scores_are_broken_by_passage_id(
    embedder: FakeEmbedder, session_factory: SessionFactory
) -> None:
    asyncio.run(
        seed(
            session_factory,
            [(2, "Higher-id", "identical text"), (1, "Lower-id", "identical text")],
        )
    )
    with TestClient(app) as client:
        response = client.get("/search", params={"q": "anything", "mode": "dense"})

    assert response.status_code == 200
    assert titles(response) == ["Lower-id", "Higher-id"]


@pytest.mark.integration
def test_equal_sparse_scores_are_broken_by_passage_id(
    embedder: FakeEmbedder, session_factory: SessionFactory
) -> None:
    asyncio.run(
        seed(
            session_factory,
            [(2, "Higher-id", "identical durable text"), (1, "Lower-id", "identical durable text")],
        )
    )
    with TestClient(app) as client:
        response = client.get("/search", params={"q": "durable", "mode": "sparse"})

    assert response.status_code == 200
    assert titles(response) == ["Lower-id", "Higher-id"]


@pytest.mark.integration
def test_a_one_character_query_is_valid(embedder: FakeEmbedder) -> None:
    with TestClient(app) as client:
        response = client.get("/search", params={"q": "x", "mode": "sparse"})

    assert response.status_code == 200


@pytest.mark.integration
def test_default_limit_returns_five_passages(
    embedder: FakeEmbedder, session_factory: SessionFactory
) -> None:
    asyncio.run(
        seed(
            session_factory,
            [(index, f"Passage-{index}", "durable checkpoints") for index in range(1, 7)],
        )
    )
    with TestClient(app) as client:
        response = client.get("/search", params={"q": "durable"})

    assert response.status_code == 200
    assert response.json()["mode"] == "sparse"
    assert len(titles(response)) == 5


@pytest.mark.integration
def test_query_cost_is_booked_before_retrieval_runs(
    session_factory: SessionFactory, clean_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    asyncio.run(seed(session_factory, [(1, "Bad", "durable checkpoints")]))

    async def fail_search(
        session: AsyncSession, vector: list[float], limit: int
    ) -> list[SearchResult]:
        raise RuntimeError("search unavailable")

    monkeypatch.setattr("living_kb.api.search_dense", fail_search)
    app.dependency_overrides[get_query_embedder] = lambda: FakeEmbedder()
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            response = client.get("/search", params={"q": "durable", "mode": "dense"})
    finally:
        app.dependency_overrides.pop(get_query_embedder, None)

    assert response.status_code == 500
    assert asyncio.run(count_costs(session_factory)) == 1
