"""Contract tests for GET /search (#10): one seam, the API, against the real test database,
with the query embedder replaced through a FastAPI dependency override.

The fixture is built so the two modes disagree (docs/contract-checklist.md section 1):
  query "durable checkpoints" embeds to e0.
  A repeats both words several times but its vector is e1 (orthogonal): sparse 1st, dense last.
  B never uses the words but its vector is e0: dense 1st, absent from sparse.
  C uses both words once, vector (e0 + e1)/sqrt(2): middle in both.
  D is not unit-length: (3, 0.3) points almost along e0, so cosine ranks it 2nd, but its
  Euclidean distance from e0 is the largest, so an L2 ordering would rank it last.
"""

import asyncio
import math
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from living_kb.api import app, get_query_embedder
from living_kb.sources.embedder import EmbeddedTexts

SessionFactory = async_sessionmaker[AsyncSession]
DIMS = 1536
QUERY = "durable checkpoints"


def basis(*weights: tuple[int, float]) -> list[float]:
    vector = [0.0] * DIMS
    for index, weight in weights:
        vector[index] = weight
    return vector


E0 = basis((0, 1.0))
E1 = basis((1, 1.0))
MIDDLE = basis((0, 1 / math.sqrt(2)), (1, 1 / math.sqrt(2)))
LONG = basis((0, 3.0), (1, 0.3))

PASSAGES = {
    "A": ("durable checkpoints, durable checkpoints: durable checkpoints keep runs safe", E1),
    "B": ("resumable workflows survive restarts without losing finished work", E0),
    "C": ("a durable job saves checkpoints now and then", MIDDLE),
    "D": ("long-running tasks resume from their last completed step", LONG),
}


class FakeQueryEmbedder:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    async def __call__(self, texts: list[str]) -> EmbeddedTexts:
        self.calls.append(list(texts))
        return {
            "vectors": [E0 for _ in texts],
            "usage": {
                "model": "text-embedding-3-small",
                "input_tokens": 7000,
                "estimated_usd": 0.00014,
            },
        }


async def _seed(session_factory: SessionFactory) -> None:
    async with session_factory() as session:
        pub = await session.scalar(
            text(
                "INSERT INTO publications (slug, name, feed_url, homepage) VALUES "
                "('example', 'Example', 'https://www.example.com/feed', 'https://www.example.com') "
                "RETURNING id"
            )
        )
        for label, (body, vector) in PASSAGES.items():
            article = await session.scalar(
                text(
                    "INSERT INTO articles (canonical_id, publication_id, url, title, status) "
                    "VALUES (:cid, :pub, :url, :title, 'ingested') RETURNING id"
                ),
                {
                    "cid": f"pub:example:post-{label.lower()}",
                    "pub": pub,
                    "url": f"https://www.example.com/p/post-{label.lower()}",
                    "title": f"Post {label}",
                },
            )
            await session.execute(
                text(
                    "INSERT INTO passages (article_id, chunk_index, text, embedding) "
                    "VALUES (:article, 0, :body, CAST(:vector AS vector))"
                ),
                {"article": article, "body": body, "vector": str(vector)},
            )
        await session.commit()


async def _rows(session_factory: SessionFactory, sql: str) -> list[Any]:
    async with session_factory() as session:
        return list((await session.execute(text(sql))).all())


@pytest.fixture
def embedder(session_factory: SessionFactory, clean_db: None) -> Iterator[FakeQueryEmbedder]:
    asyncio.run(_seed(session_factory))
    fake = FakeQueryEmbedder()
    app.dependency_overrides[get_query_embedder] = lambda: fake
    yield fake
    app.dependency_overrides.pop(get_query_embedder, None)


def _titles(response: Any) -> list[str]:
    return [result["title"] for result in response.json()["results"]]


@pytest.mark.integration
def test_sparse_search_returns_only_matching_passages_best_first(
    embedder: FakeQueryEmbedder,
) -> None:
    with TestClient(app) as client:
        response = client.get("/search", params={"q": QUERY, "mode": "sparse"})

    assert response.status_code == 200
    assert _titles(response) == ["Post A", "Post C"]
    scores = [result["score"] for result in response.json()["results"]]
    assert scores[0] > scores[1] > 0


@pytest.mark.integration
def test_dense_search_orders_by_cosine_similarity_with_comparable_scores(
    embedder: FakeQueryEmbedder,
) -> None:
    with TestClient(app) as client:
        response = client.get("/search", params={"q": QUERY, "mode": "dense"})

    assert response.status_code == 200
    assert _titles(response) == ["Post B", "Post D", "Post C", "Post A"]
    scores = [result["score"] for result in response.json()["results"]]
    # score = 1 - cosine distance: identical, nearly aligned, 45 degrees, orthogonal.
    assert scores == pytest.approx([1.0, 3 / math.sqrt(9.09), 1 / math.sqrt(2), 0.0], abs=1e-6)
    assert embedder.calls == [[QUERY]]


@pytest.mark.integration
def test_the_same_query_ranks_differently_in_the_two_modes(embedder: FakeQueryEmbedder) -> None:
    # The point of #10: keyword overlap and meaning are different signals.
    with TestClient(app) as client:
        sparse = _titles(client.get("/search", params={"q": QUERY, "mode": "sparse"}))
        dense = _titles(client.get("/search", params={"q": QUERY, "mode": "dense"}))

    assert sparse[0] == "Post A" and dense[0] == "Post B"
    assert "Post B" not in sparse


@pytest.mark.integration
def test_results_carry_the_passage_text_and_its_article_for_citation(
    embedder: FakeQueryEmbedder,
) -> None:
    with TestClient(app) as client:
        (first, *_) = client.get("/search", params={"q": QUERY, "mode": "dense"}).json()["results"]

    assert set(first) == {"text", "title", "url", "score"}
    assert first["text"] == PASSAGES["B"][0]
    assert (first["title"], first["url"]) == ("Post B", "https://www.example.com/p/post-b")


@pytest.mark.integration
def test_the_defaults_are_sparse_mode_and_five_results(embedder: FakeQueryEmbedder) -> None:
    with TestClient(app) as client:
        response = client.get("/search", params={"q": QUERY})

    assert response.json()["mode"] == "sparse"
    assert embedder.calls == []


@pytest.mark.integration
def test_limit_caps_the_number_of_results(embedder: FakeQueryEmbedder) -> None:
    with TestClient(app) as client:
        response = client.get("/search", params={"q": QUERY, "mode": "dense", "limit": 2})

    assert _titles(response) == ["Post B", "Post D"]


@pytest.mark.integration
@pytest.mark.parametrize(
    "params",
    [
        {"q": QUERY, "limit": 0},
        {"q": QUERY, "limit": 26},
        {"q": QUERY, "mode": "bm25"},
        {"q": ""},
        {"q": "   "},
        {},
        {"q": "x" * 501},
    ],
    ids=["limit-0", "limit-26", "unknown-mode", "empty", "blank", "missing", "too-long"],
)
def test_invalid_requests_are_rejected_before_any_search_or_paid_call(
    embedder: FakeQueryEmbedder, session_factory: SessionFactory, params: dict[str, object]
) -> None:
    with TestClient(app) as client:
        response = client.get("/search", params={**params, "mode": params.get("mode", "dense")})

    assert response.status_code == 422
    assert embedder.calls == []
    assert asyncio.run(_rows(session_factory, "SELECT count(*) FROM costs")) == [(0,)]


@pytest.mark.integration
def test_limits_at_the_edges_are_accepted(embedder: FakeQueryEmbedder) -> None:
    with TestClient(app) as client:
        one = client.get("/search", params={"q": QUERY, "mode": "dense", "limit": 1})
        many = client.get("/search", params={"q": QUERY, "mode": "dense", "limit": 25})
        longest = client.get("/search", params={"q": "x" * 500, "mode": "sparse"})

    assert (one.status_code, many.status_code, longest.status_code) == (200, 200, 200)
    assert len(one.json()["results"]) == 1 and len(many.json()["results"]) == 4


@pytest.mark.integration
@pytest.mark.parametrize(
    "query",
    ["C++ & (agents", "!!:*", "durable | | checkpoints", "'unbalanced", "a <-> b", "-durable"],
)
def test_operator_text_is_never_parsed_as_query_syntax(
    embedder: FakeQueryEmbedder, query: str
) -> None:
    # docs/contract-checklist.md 4c: the query is text from outside. A strict tsquery
    # parser would turn these into a server error.
    with TestClient(app) as client:
        response = client.get("/search", params={"q": query, "mode": "sparse"})

    assert response.status_code == 200


@pytest.mark.integration
def test_a_dense_search_records_its_paid_query_embedding_in_the_costs_ledger(
    embedder: FakeQueryEmbedder, session_factory: SessionFactory
) -> None:
    # Purpose of #8: the costs table tells the truth about spend. Embedding a query is a
    # paid call even though no article is involved.
    with TestClient(app) as client:
        client.get("/search", params={"q": QUERY, "mode": "dense"})
        client.get("/search", params={"q": QUERY, "mode": "dense"})

    rows = asyncio.run(
        _rows(
            session_factory,
            "SELECT call_id, article_id, model, input_tokens, estimated_usd FROM costs",
        )
    )
    assert len(rows) == 2
    assert len({row.call_id for row in rows}) == 2
    assert all(row.call_id and row.article_id is None for row in rows)
    assert all((row.model, row.input_tokens) == ("text-embedding-3-small", 7000) for row in rows)
    assert all(float(row.estimated_usd) == pytest.approx(0.00014) for row in rows)


@pytest.mark.integration
def test_a_sparse_search_is_free_and_records_nothing(
    embedder: FakeQueryEmbedder, session_factory: SessionFactory
) -> None:
    with TestClient(app) as client:
        client.get("/search", params={"q": QUERY, "mode": "sparse"})

    assert embedder.calls == []
    assert asyncio.run(_rows(session_factory, "SELECT count(*) FROM costs")) == [(0,)]


class FailingEmbedder:
    async def __call__(self, texts: list[str]) -> EmbeddedTexts:
        raise ConnectionError("embedding provider unreachable")


@pytest.mark.integration
def test_an_unreachable_embedding_provider_is_a_503_and_records_nothing(
    embedder: FakeQueryEmbedder, session_factory: SessionFactory
) -> None:
    app.dependency_overrides[get_query_embedder] = lambda: FailingEmbedder()

    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/search", params={"q": QUERY, "mode": "dense"})

    assert response.status_code == 503
    assert asyncio.run(_rows(session_factory, "SELECT count(*) FROM costs")) == [(0,)]


@pytest.mark.integration
def test_without_an_override_dense_search_goes_through_the_production_embedder(
    session_factory: SessionFactory, clean_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Wiring (checklist 4b): the default dependency must be the same embedder port the
    ingest pipeline uses. The paid call is replaced at OpenAIEmbedder.embed: no network."""
    from living_kb.config import settings
    from living_kb.sources.embedder import OpenAIEmbedder

    asyncio.run(_seed(session_factory))
    seen: list[list[str]] = []

    async def fake_embed(self: OpenAIEmbedder, texts: list[str]) -> EmbeddedTexts:
        seen.append(list(texts))
        return await FakeQueryEmbedder()(texts)

    monkeypatch.setattr(settings, "openai_api_key", "sk-test-not-real")
    monkeypatch.setattr(OpenAIEmbedder, "embed", fake_embed)
    app.dependency_overrides.pop(get_query_embedder, None)

    with TestClient(app) as client:
        response = client.get("/search", params={"q": QUERY, "mode": "dense", "limit": 1})

    assert response.status_code == 200
    assert _titles(response) == ["Post B"]
    assert seen == [[QUERY]]
