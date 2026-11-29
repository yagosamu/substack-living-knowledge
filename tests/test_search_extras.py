"""Behavioural extras for #10: ranking functions, boundaries, tie-breaks and cost timing."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any, cast

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from living_kb.api import app, get_query_embedder
from living_kb.config import settings
from living_kb.inngest_app import LazyEmbedder
from living_kb.retrieval import DENSE_SQL, SearchResult, search_dense
from living_kb.sources.embedder import EmbeddedTexts

SessionFactory = async_sessionmaker[AsyncSession]
VECTOR = "[1," + ",".join("0" for _ in range(1535)) + "]"
FAKE_MODEL = "extras-query-model-v1"


class FakeEmbedder:
    def __init__(self, vector: list[float] | None = None) -> None:
        self.calls: list[list[str]] = []
        self.vector = vector
        self.model = FAKE_MODEL
        self.input_tokens = 12
        self.estimated_usd = 0.000001

    async def __call__(self, texts: list[str]) -> EmbeddedTexts:
        self.calls.append(list(texts))
        vector = self.vector if self.vector is not None else [1.0] + [0.0] * 1535
        return {
            "vectors": [list(vector) for _ in texts],
            "usage": {
                "model": self.model,
                "input_tokens": self.input_tokens,
                "estimated_usd": self.estimated_usd,
            },
        }


class FailingEmbedder:
    def __init__(self, error: Exception) -> None:
        self.error = error

    async def __call__(self, texts: list[str]) -> EmbeddedTexts:
        raise self.error


class FakeRows:
    def __init__(self, rows: list[Any]) -> None:
        self.rows = rows

    def all(self) -> list[Any]:
        return self.rows


class UnorderedDenseSession:
    def __init__(self) -> None:
        self.rows = [
            SimpleNamespace(
                id=passage_id,
                text=f"text-{passage_id}",
                title=f"Id-{passage_id}",
                url=f"https://extras.test/{passage_id}",
                distance=0.5,
            )
            for passage_id in range(6, 0, -1)
        ]

    async def execute(self, statement: Any, params: Any) -> FakeRows:
        return FakeRows(self.rows)


def basis_vector(dim: int) -> str:
    return "[" + ",".join("1" if index == dim else "0" for index in range(1536)) + "]"


async def seed_vectors(
    session_factory: SessionFactory, passages: list[tuple[int, str, str, str]]
) -> None:
    async with session_factory() as session:
        pub = await session.scalar(
            text(
                "INSERT INTO publications (slug, name, feed_url, homepage) VALUES "
                "('extras', 'Extras', 'https://extras.test/feed', 'https://extras.test') "
                "RETURNING id"
            )
        )
        for passage_id, label, body, vector in passages:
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
                {"id": passage_id, "article": article, "body": body, "vector": vector},
            )
        await session.commit()


async def seed(session_factory: SessionFactory, passages: list[tuple[int, str, str]]) -> None:
    await seed_vectors(
        session_factory,
        [(passage_id, label, body, VECTOR) for passage_id, label, body in passages],
    )


async def seed_bulk(session_factory: SessionFactory, count: int) -> None:
    async with session_factory() as session:
        pub = await session.scalar(
            text(
                "INSERT INTO publications (slug, name, feed_url, homepage) VALUES "
                "('extras', 'Extras', 'https://extras.test/feed', 'https://extras.test') "
                "RETURNING id"
            )
        )
        await session.execute(
            text(
                """
                WITH data AS (
                    SELECT i,
                           CAST(ARRAY(
                               SELECT CASE WHEN dim = ((i % 1536) + 1)
                                           THEN 1.0::real ELSE 0.0::real END
                               FROM generate_series(1, 1536) AS dim
                           ) AS vector) AS embedding
                    FROM generate_series(1, :count) AS i
                ), inserted AS (
                    INSERT INTO articles (canonical_id, publication_id, url, title, status)
                    SELECT 'pub:extras:bulk-' || i, :pub,
                           'https://extras.test/bulk/' || i, 'Bulk ' || i, 'ingested'
                    FROM data
                    RETURNING id, canonical_id
                )
                INSERT INTO passages (article_id, chunk_index, text, embedding)
                SELECT inserted.id, 0, 'durable checkpoints ' || data.i, data.embedding
                FROM data
                JOIN inserted ON inserted.canonical_id = 'pub:extras:bulk-' || data.i
                """
            ),
            {"count": count, "pub": pub},
        )
        await session.commit()
    async with session_factory() as session:
        await session.execute(text("ANALYZE passages"))
        await session.execute(text("ANALYZE articles"))


async def only_cost(session_factory: SessionFactory) -> dict[str, Any]:
    async with session_factory() as session:
        row = (
            (
                await session.execute(
                    text(
                        "SELECT call_id, article_id, model, input_tokens, output_tokens, "
                        "estimated_usd FROM costs"
                    )
                )
            )
            .mappings()
            .one()
        )
        return dict(row)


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
    asyncio.run(seed_bulk(session_factory, 2000))

    async def plan() -> list[str]:
        async with session_factory() as session:
            rows = (
                await session.execute(
                    text(f"EXPLAIN {DENSE_SQL}"),
                    {"vector": VECTOR, "limit": 25},
                )
            ).all()
            return [str(row[0]) for row in rows]

    assert any(
        "Index Scan using ix_passages_embedding_hnsw" in line for line in asyncio.run(plan())
    )


@pytest.mark.integration
def test_dense_sql_returns_the_nearest_rows_not_the_farthest(
    embedder: FakeEmbedder, session_factory: SessionFactory
) -> None:
    asyncio.run(
        seed_vectors(
            session_factory,
            [
                (index + 1, f"Basis-{index}", "durable checkpoints", basis_vector(index))
                for index in range(6)
            ],
        )
    )
    with TestClient(app) as client:
        response = client.get("/search", params={"q": "anything", "mode": "dense", "limit": 2})

    assert response.status_code == 200
    assert titles(response)[0] == "Basis-0"
    assert response.json()["results"][0]["score"] == pytest.approx(1.0, abs=1e-6)


def test_dense_ties_are_broken_by_passage_id_even_when_sql_rows_are_unordered() -> None:
    session = cast(AsyncSession, UnorderedDenseSession())
    results = asyncio.run(search_dense(session, [1.0] + [0.0] * 1535, 6))

    assert [result["title"] for result in results] == [f"Id-{index}" for index in range(1, 7)]


@pytest.mark.integration
def test_equal_scores_are_broken_by_passage_id(
    embedder: FakeEmbedder, session_factory: SessionFactory
) -> None:
    asyncio.run(
        seed(
            session_factory,
            [(passage_id, f"Id-{passage_id}", "identical text") for passage_id in range(6, 0, -1)],
        )
    )
    with TestClient(app) as client:
        response = client.get("/search", params={"q": "anything", "mode": "dense", "limit": 6})

    assert response.status_code == 200
    assert response.json()["mode"] == "dense"
    assert titles(response) == [f"Id-{passage_id}" for passage_id in range(1, 7)]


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


@pytest.mark.integration
def test_sparse_honours_the_requested_limit(
    embedder: FakeEmbedder, session_factory: SessionFactory
) -> None:
    asyncio.run(
        seed(
            session_factory,
            [(index, f"Limited-{index}", "durable checkpoints") for index in range(1, 7)],
        )
    )
    with TestClient(app) as client:
        response = client.get("/search", params={"q": "durable", "mode": "sparse", "limit": 2})

    assert response.status_code == 200
    assert len(titles(response)) == 2


@pytest.mark.integration
def test_dense_cost_row_comes_from_the_embedder_usage(
    embedder: FakeEmbedder, session_factory: SessionFactory
) -> None:
    asyncio.run(seed(session_factory, [(1, "Costed", "durable checkpoints")]))
    with TestClient(app) as client:
        response = client.get("/search", params={"q": "durable", "mode": "dense"})

    assert response.status_code == 200
    row = asyncio.run(only_cost(session_factory))
    assert row["model"] == embedder.model == FAKE_MODEL
    assert row["model"] != settings.embedding_model
    assert row["input_tokens"] == embedder.input_tokens == 12
    assert row["output_tokens"] == 0
    assert row["article_id"] is None
    assert row["call_id"]


@pytest.mark.integration
def test_query_is_embedded_verbatim(embedder: FakeEmbedder) -> None:
    query = "  Mixed CASE Checkpoints  "
    with TestClient(app) as client:
        response = client.get("/search", params={"q": query, "mode": "dense"})

    assert response.status_code == 200
    assert embedder.calls == [[query]]


@pytest.mark.integration
@pytest.mark.parametrize("error", [RuntimeError("boom"), ValueError("bad")])
def test_any_embedder_exception_is_503_without_cost(
    error: Exception, session_factory: SessionFactory, clean_db: None
) -> None:
    app.dependency_overrides[get_query_embedder] = lambda: FailingEmbedder(error)
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            response = client.get("/search", params={"q": "durable", "mode": "dense"})
    finally:
        app.dependency_overrides.pop(get_query_embedder, None)

    assert response.status_code == 503
    assert asyncio.run(count_costs(session_factory)) == 0


def test_default_embedder_is_lazy_without_an_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr(settings, "openai_api_key", None)

    def forbidden_get(self: LazyEmbedder) -> Any:
        raise AssertionError("OpenAI client was constructed during dependency setup")

    monkeypatch.setattr(LazyEmbedder, "_get", forbidden_get)
    embedder = asyncio.run(get_query_embedder())

    assert isinstance(embedder, LazyEmbedder)
    assert embedder._inner is None
